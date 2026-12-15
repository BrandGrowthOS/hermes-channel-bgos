"""Connected apps through the platform registration, inbound turn and HTTP wire."""

import asyncio
import base64
import hashlib
import json
import secrets
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from hermes_channel_bgos.bgos_adapter import BasePlatformAdapter, BGOSAdapter
from hermes_channel_bgos.config import BgosConfig
from plugins.platforms.bgos import adapter as platform

ACTION = {"connectionId": "account_example", "tool": "CALENDAR_UPDATE", "arguments": {"title": "café"}}
UNKNOWN = "The server did not confirm the outcome. Do not retry automatically."
OWNER_ONLY = "Only the owner can use these app connections."


def encoded(value):
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode()


@pytest.fixture
def tools(monkeypatch):
    entries = {}

    def register_tool(**entry):
        assert entry["name"] not in entries
        entries[entry["name"]] = entry

    monkeypatch.setattr(platform, "resolve_platform_hint", lambda: "")
    platform.register(SimpleNamespace(register_platform=lambda **kw: None, register_tool=register_tool))
    return entries


@pytest.fixture
def wire(monkeypatch):
    requests = []
    state = SimpleNamespace(status=200, response={}, requests=requests)

    async def receive(request):
        requests.append(request)
        if getattr(state, "wait", None):
            state.started.set()
            await state.wait.wait()
        if isinstance(state.response, Exception):
            raise state.response
        return httpx.Response(state.status, json=state.response)

    monkeypatch.setattr(
        httpx, "AsyncClient", partial(httpx.AsyncClient, transport=httpx.MockTransport(receive))
    )
    return state


@pytest.fixture
def host(monkeypatch, tools, wire):
    aid = secrets.randbelow(10000) + 1
    pairing = secrets.token_urlsafe()
    adapter = BGOSAdapter(BgosConfig("https://example.test/api/v1", pairing))
    adapter.pairing_user_id = "owner"
    adapter._state.set_route(aid, "default")
    row = {
        "assistant_id": aid,
        "chat_id": secrets.randbelow(10000) + 1,
        "message_id": secrets.randbelow(10000) + 1,
        "user_id": "owner",
        "sender_user_id": "owner",
        "sender_relationship": "owner",
        "chat_kind": "main",
        "text": "List my apps.",
    }
    key = Ed25519PrivateKey.generate()
    public = key.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    key_id = f"a{aid}.{encoded(hashlib.sha256(public).digest())}"
    path = adapter._hermes_home / "secrets" / f"bgos-signing-{aid}.json"
    path.parent.mkdir(mode=0o700, exist_ok=True)
    private = key.private_bytes(
        serialization.Encoding.DER, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    path.write_text(json.dumps({"keyId": key_id, "privateKey": encoded(private)}))
    path.chmod(0o600)

    async def dispatch(name, args, inbound=None):
        answers = []

        async def gateway_background(self, event, session_key):
            answers.append(await tools[name]["handler"](args, task_id="test"))

        async def gateway_queue(self, event):
            if getattr(wire, "queued_text", None):
                event.text += wire.queued_text
            await self._process_message_background(event, "session")

        monkeypatch.setattr(BasePlatformAdapter, "_process_message_background", gateway_background)
        monkeypatch.setattr(BasePlatformAdapter, "handle_message", gateway_queue)
        await adapter._handle_inbound(row if inbound is None else inbound, batchable=False)
        return answers.pop()

    def check(method, suffix, body=None, timeout=30):
        (request,) = wire.requests
        assert (request.method, str(request.url)) == (
            method,
            f"https://example.test/api/v1/app-connections/agents/{aid}/{suffix}",
        )
        assert (json.loads(request.content) if request.content else None) == body
        h = request.headers
        assert h["X-BGOS-Pairing"] == pairing
        assert h["X-Caller-Assistant-Id"] == str(aid)
        assert h["X-BGOS-A2A-Key-Id"] == key_id
        assert request.extensions["timeout"]["read"] == timeout
        canonical = "\n".join(
            (
                "BGOS-A2A-V1",
                method,
                request.url.path,
                str(aid),
                str(aid),
                "",
                hashlib.sha256(request.content).hexdigest(),
                "",
                h["X-BGOS-A2A-Timestamp"],
                h["X-BGOS-A2A-Nonce"],
            )
        )
        prefix, signature = h["X-BGOS-A2A-Signature"].split("=", 1)
        assert prefix == "v1"
        key.public_key().verify(base64.urlsafe_b64decode(signature + "=="), canonical.encode())

    return SimpleNamespace(dispatch=dispatch, check=check, row=row, path=path, adapter=adapter)


def test_platform_registers_three_tools(tools):
    assert list(tools) == ["apps_list", "apps_tools", "apps_run"]
    for name, entry in tools.items():
        assert entry["toolset"] == "bgos" and entry["is_async"]
        schema = entry["schema"]
        assert schema["name"] == name
        assert schema["parameters"]["additionalProperties"] is False
        assert "owner grants apps per agent" in schema["description"]
        assert "Reads run directly" in schema["description"]
        assert "owner's tap" in schema["description"] and "recorded" in schema["description"]


async def test_list_grants(host, wire):
    wire.response = {
        "connections": [{"id": "account_example", "app": "calendar", "status": "connected"}]
    }
    row = {k: v for k, v in host.row.items() if not k.startswith("sender_")}
    row["sender"] = {"userId": "owner", "relationship": "owner"}
    assert json.loads(await host.dispatch("apps_list", {}, row)) == wire.response
    host.check("GET", "grants")


@pytest.mark.parametrize(
    "args,query",
    [
        ({}, ""),
        (
            {"app": "calendar", "search": "work & home", "cursor": "a/b="},
            "?app=calendar&search=work+%26+home&cursor=a%2Fb%3D",
        ),
    ],
)
async def test_catalog_page(host, wire, args, query):
    wire.response = {
        "tools": [{"name": "CALENDAR_READ", "inputSchema": {"type": "object"}}],
        "nextCursor": "more",
    }
    assert json.loads(await host.dispatch("apps_tools", args)) == wire.response
    host.check("GET", "tools" + query)


@pytest.mark.parametrize(
    "data", [{"items": []}, {"withheld": True, "reason": "The action ran. Do not run it again."}]
)
async def test_completed_read(host, wire, data):
    body = {**ACTION, "tool": "CALENDAR_READ"}
    wire.response = {"successful": True, "data": data, "error": None}
    assert json.loads(await host.dispatch("apps_run", body)) == wire.response
    host.check("POST", "execute", body, timeout=135)


async def test_pending_change_waits_for_one_owner_decision(host, wire, tools):
    wire.started, wire.wait = asyncio.Event(), asyncio.Event()
    wire.response = {"successful": True, "data": {}, "error": None}
    pending = asyncio.create_task(host.dispatch("apps_run", ACTION))
    try:
        await asyncio.wait_for(wire.started.wait(), 1)
        assert not pending.done()
        wording = tools["apps_run"]["schema"]["description"]
        assert "owner has been asked and nothing has run yet" in wording
        assert "Do not submit it again." in wording
    finally:
        wire.wait.set()
        answer = await pending
    assert json.loads(answer) == wire.response
    host.check("POST", "execute", ACTION, timeout=135)


@pytest.mark.parametrize(
    "status,response,text",
    [
        (
            403,
            {"message": "You need a grant for this app and agent."},
            "HTTP 403. You need a grant for this app and agent.",
        ),
        (403, {"message": "The write was denied."}, "HTTP 403. The write was denied."),
        (
            403,
            {"message": "The approval timed out."},
            "HTTP 403. The approval timed out. Nothing ran. Do not retry automatically.",
        ),
        (503, {"message": "Unavailable."}, "HTTP 503. Unavailable. " + UNKNOWN),
        (200, {"successful": False, "error": "x" * 499 + "🌐"}, "x" * 499),
        (200, {"successful": False}, "The app could not complete this action."),
        (307, {}, UNKNOWN),
        (200, {}, UNKNOWN),
        (200, httpx.ReadError("closed"), UNKNOWN),
    ],
)
async def test_execute_returns_clear_text_once(host, wire, status, response, text):
    wire.status, wire.response = status, response
    assert await host.dispatch("apps_run", ACTION) == text
    assert len(wire.requests) == 1


@pytest.mark.parametrize(
    "name,args,prefix",
    [
        ("apps_list", {"assistantId": "other"}, "apps_list takes no arguments."),
        *[
            ("apps_tools", args, "Use an app name")
            for args in (
                {"app": "UPPER"},
                {"app": "a" * 65},
                {"search": "🌐" * 51},
                {"search": "a\x7fb"},
                {"cursor": "a" * 8193},
                {"extra": "x"},
                {"app": None},
            )
        ],
        *[
            ("apps_run", args, "Provide a connectionId")
            for args in (
                {**ACTION, "connectionId": "a" * 129},
                {**ACTION, "tool": "lower"},
                {**ACTION, "arguments": []},
                {"tool": "READ"},
                {**ACTION, "extra": "x"},
            )
        ],
    ],
)
async def test_bad_input_stops_locally(host, wire, name, args, prefix):
    assert (await host.dispatch(name, args)).startswith(prefix)
    assert wire.requests == []


@pytest.mark.parametrize(
    "overrides",
    [
        {"sender_user_id": "recipient"},
        {"sender_relationship": "shared_recipient"},
        {"sender": {"userId": "recipient", "relationship": "owner"}},
        {"sender_user_id": None},
        {"sender_type": "room_agent", "sender_assistant_id": 10001},
        {"senderType": "external_email"},
        {"isSharedRecipient": True},
        {"chat_kind": "group"},
        {"groupContext": {}},
    ],
)
async def test_untrusted_turn_stops_locally(host, wire, overrides):
    assert await host.dispatch("apps_list", {}, {**host.row, **overrides}) == OWNER_ONLY
    assert wire.requests == []


async def test_other_platform_has_no_authority(tools):
    assert await tools["apps_list"]["handler"]({}) == OWNER_ONLY


@pytest.mark.parametrize("issue", ["missing", "malformed", "other agent"])
async def test_unusable_signing_identity(host, wire, issue):
    if issue == "missing":
        host.path.unlink()
    elif issue == "malformed":
        host.path.write_text("{}")
    else:
        record = json.loads(host.path.read_text())
        host.path.write_text(json.dumps({**record, "keyId": "other"}))
    assert (
        await host.dispatch("apps_list", {})
        == "This computer needs a signing identity for this agent to use connected apps."
    )
    assert wire.requests == []


async def test_mixed_batch_cannot_borrow_last_senders_access(host, tools, wire, monkeypatch):
    answers = []

    async def background(self, event, session_key):
        answers.append(await tools["apps_list"]["handler"]({}))

    async def queue(self, event):
        await self._process_message_background(event, "session")

    monkeypatch.setattr(BasePlatformAdapter, "_process_message_background", background)
    monkeypatch.setattr(BasePlatformAdapter, "handle_message", queue)
    await host.adapter._handle_inbound({**host.row, "sender_user_id": "recipient"})
    await host.adapter._handle_inbound({**host.row, "message_id": host.row["message_id"] + 1})
    # Changing sender closes the recipient's batch before the owner runs.
    assert answers == [OWNER_ONLY]
    assert wire.requests == []
    await asyncio.gather(*host.adapter._pending_text_tasks.values())
    denied, granted = answers
    assert denied == OWNER_ONLY
    assert json.loads(granted) == wire.response
    host.check("GET", "grants")


def test_legacy_shim_registers_the_same_tools(monkeypatch):
    import runpy
    import sys

    seen = []

    def register(**entry):
        seen.append(entry["name"])

    monkeypatch.setitem(
        sys.modules, "tools.registry", SimpleNamespace(registry=SimpleNamespace(register=register))
    )
    root = Path(__file__).resolve().parents[1] / "hermes-fork-patch"
    runpy.run_path(str(root / "gateway-platforms-bgos.py"))
    assert seen == ["apps_list", "apps_tools", "apps_run"]
    patch = (root / "0001-bgos-integration.patch").read_text()
    assert "+register_connected_apps(registry.register)" in patch
    assert all(f'"{name}"' in patch for name in seen)


async def test_gateway_merged_turn_needs_fresh_authority(host, wire):
    wire.queued_text = "\nAnother queued speaker's request."
    assert await host.dispatch("apps_list", {}) == OWNER_ONLY
    assert wire.requests == []


async def test_catalog_transport_failure_is_plain_text(host, wire):
    wire.response = httpx.ReadError("closed")
    assert (
        await host.dispatch("apps_tools", {}) == "The connected app service could not return a result."
    )
    assert len(wire.requests) == 1


async def test_catalog_accepts_limits(host, wire):
    args = {"app": "a" * 64, "cursor": "x" * 8192, "search": "🌐" * 50}
    assert json.loads(await host.dispatch("apps_tools", args)) == wire.response
    assert dict(wire.requests[0].url.params) == args
