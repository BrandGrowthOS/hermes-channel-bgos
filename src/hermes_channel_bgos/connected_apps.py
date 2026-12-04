"""The three owner-granted app tools offered by the BGOS platform."""

from __future__ import annotations

import base64
import contextvars
import hashlib
import json
import os
import re
import stat
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any

import httpx
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from .bgos_api import BgosApi, BgosApiError
from .config import BgosConfig


@dataclass(frozen=True)
class AppTurn:
    config: BgosConfig
    assistant_id: int
    secrets_dir: Path


# Set when the gateway starts processing the actual event, including queued events.
app_turn: contextvars.ContextVar[AppTurn | None] = contextvars.ContextVar("bgos_app_turn", default=None)


def app_owner_from_inbound(data: dict) -> str | None:
    """Read the server's author block. The envelope user_id is the pairing owner."""
    if (
        data.get("sender_type") not in (None, "user")
        or data.get("sender_assistant_id") is not None
        or data.get("peer_conversation_id") is not None
        or data.get("chat_kind", data.get("chatKind", "main")) != "main"
        or any(
            key in data
            for key in ("groupContext", "group_context", "meetingContext", "meeting_context")
        )
        or data.get("isSharedRecipient", data.get("is_shared_recipient", False)) is not False
    ):
        return None
    sender = data.get("sender")
    if isinstance(sender, dict):
        author = sender.get("userId")
        if sender.get("relationship") != "owner":
            return None
        if data.get("sender_user_id", author) != author:
            return None
    elif sender in (None, "user"):
        author = data.get("sender_user_id")
    else:
        return None
    relationship = data.get("sender_relationship", "owner" if isinstance(sender, dict) else None)
    return author if isinstance(author, str) and author and relationship == "owner" else None


_GUIDANCE = "The owner grants apps per agent. Reads run directly. A change waits for the owner's tap. Every use of an action is recorded."
_UNCONFIRMED = "The server did not confirm the outcome. Do not retry automatically."
_NEEDS_IDENTITY = "This computer needs a signing identity for this agent to use connected apps."


@dataclass(frozen=True)
class AppTool:
    route: str
    description: str
    properties: dict[str, dict[str, Any]]
    required: tuple[str, ...]
    input_error: str

    def accepts(self, args: dict) -> bool:
        if (
            not isinstance(args, dict)
            or args.keys() - self.properties.keys()
            or not args.keys() >= set(self.required)
        ):
            return False
        for field, value in args.items():
            rule = self.properties[field]
            if rule["type"] == "object":
                if not isinstance(value, dict):
                    return False
                continue
            if not isinstance(value, str):
                return False
            if (
                "maxLength" in rule
                and len(value.encode("utf-16-le", "surrogatepass")) > 2 * rule["maxLength"]
            ):
                return False
            if "pattern" in rule and re.fullmatch(rule["pattern"], value) is None:
                return False
        return True


_TOOLS = {
    "apps_list": AppTool(
        "grants",
        "List the app connections granted to this agent, with their ids and status.",
        {},
        (),
        "apps_list takes no arguments.",
    ),
    "apps_tools": AppTool(
        "tools",
        "Search the actions a granted app offers and read their input schemas. Use nextCursor for the next page.",
        {
            "app": {
                "type": "string",
                "pattern": "^[a-z0-9][a-z0-9_-]{0,63}$",
                "description": "App name from apps_list. Omit to search all granted apps.",
            },
            "search": {
                "type": "string",
                "maxLength": 100,
                "pattern": r"^[^\u0000-\u001f\u007f-\u009f]*$",
                "description": "Words to search for in the action catalog.",
            },
            "cursor": {
                "type": "string",
                "maxLength": 8192,
                "description": "The nextCursor from the previous page.",
            },
        },
        (),
        "Use an app name from apps_list, up to 100 search characters, and a cursor from apps_tools.",
    ),
    "apps_run": AppTool(
        "execute",
        "Run one action on a granted connection. While approval is pending, the owner has been asked and nothing has run yet. Wait for this call. Do not submit it again.",
        {
            "connectionId": {
                "type": "string",
                "pattern": "^[A-Za-z0-9_-]{1,128}$",
                "description": "Connection id from apps_list.",
            },
            "tool": {
                "type": "string",
                "pattern": "^[A-Z][A-Z0-9_]{0,127}$",
                "description": "Action name from apps_tools.",
            },
            "arguments": {
                "type": "object",
                "description": "Inputs matching the action schema. Use {} for an action with no inputs.",
            },
        },
        ("connectionId", "tool", "arguments"),
        "Provide a connectionId from apps_list, a tool name from apps_tools, and an arguments object.",
    ),
}


def register_connected_apps(register: Callable[..., Any]) -> None:
    for name, tool in _TOOLS.items():
        description = f"{tool.description} {_GUIDANCE}"
        schema = {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": tool.properties,
                "required": list(tool.required),
                "additionalProperties": False,
            },
        }
        register(
            name=name,
            toolset="bgos",
            schema=schema,
            handler=partial(_run, tool),
            description=description,
            is_async=True,
        )


def _base64url(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def _request_signer(turn: AppTurn) -> Callable[[httpx.Request], dict[str, str]]:
    """Load the addressed agent's owner-provisioned signing-key response."""
    path = turn.secrets_dir / f"bgos-signing-{turn.assistant_id}.json"
    with open(path, "rb", opener=_open_private_key) as stream:
        record = json.load(stream)
    secret = record["privateKey"]
    key = serialization.load_der_private_key(base64.urlsafe_b64decode(secret + "==="), password=None)
    if not isinstance(key, Ed25519PrivateKey):
        raise TypeError("Invalid signing identity")
    public = key.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    aid = str(turn.assistant_id)
    key_id = f"a{aid}.{_base64url(hashlib.sha256(public).digest())}"
    if record["keyId"] != key_id:
        raise ValueError("Signing identity mismatch")

    def sign(request: httpx.Request) -> dict[str, str]:
        timestamp, nonce = str(int(time.time())), str(uuid.uuid4())
        path = (
            re.sub(r"/+", "/", request.url.raw_path.partition(b"?")[0].decode("ascii")).rstrip("/")
            or "/"
        )
        canonical = "\n".join(
            (
                "BGOS-A2A-V1",
                request.method,
                path,
                aid,
                aid,
                "",
                hashlib.sha256(request.content).hexdigest(),
                "",
                timestamp,
                nonce,
            )
        )
        return {
            "X-BGOS-A2A-Key-Id": key_id,
            "X-BGOS-A2A-Timestamp": timestamp,
            "X-BGOS-A2A-Nonce": nonce,
            "X-BGOS-A2A-Signature": "v1=" + _base64url(key.sign(canonical.encode())),
        }

    return sign


def _open_private_key(path: str, flags: int) -> int:
    fd = os.open(path, flags | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or (
        os.name == "posix" and (info.st_mode & 0o077 or info.st_uid != os.getuid())
    ):
        os.close(fd)
        raise ValueError("Signing identity must be private")
    return fd


def _bounded_reason(reason: str) -> str:
    return reason.encode("utf-16-le", "surrogatepass")[:1000].decode("utf-16-le", "ignore")


async def _run(tool: AppTool, args: dict, **kwargs: Any) -> str:
    turn = app_turn.get()
    if turn is None:
        return "Only the owner can use these app connections."
    if type(turn.assistant_id) is not int or not 1 <= turn.assistant_id <= 2147483647:
        return "This agent needs a valid assistant id."
    if not tool.accepts(args):
        return tool.input_error
    try:
        sign = _request_signer(turn)
    except (OSError, KeyError, TypeError, ValueError, UnsupportedAlgorithm):
        return _NEEDS_IDENTITY

    execute = tool.route == "execute"
    try:
        # The gateway runs tool handlers on worker loops. Each client lives
        # and closes on the loop that uses it.
        async with BgosApi(turn.config) as api:
            result = await api.connected_app_request(turn.assistant_id, tool.route, args, sign)
        if execute:
            if isinstance(result, dict) and result.get("successful") is False:
                reason = result.get("error")
                return (
                    _bounded_reason(reason)
                    if isinstance(reason, str) and reason
                    else "The app could not complete this action."
                )
            if not isinstance(result, dict) or result.get("successful") is not True:
                return _UNCONFIRMED
        return json.dumps(result, ensure_ascii=False)
    except BgosApiError as error:
        reason = error.body.get("message") if isinstance(error.body, dict) else None
        if not isinstance(reason, str):
            reason = "The connected app request failed."
        text = f"HTTP {error.status}. {_bounded_reason(reason)}"
        if execute and error.status == 403 and reason == "The approval timed out.":
            return text + " Nothing ran. Do not retry automatically."
        if execute and error.status >= 500:
            return text + " " + _UNCONFIRMED
        return text
    except (httpx.HTTPError, OSError, ValueError, TypeError, RuntimeError, RecursionError):
        return _UNCONFIRMED if execute else "The connected app service could not return a result."
