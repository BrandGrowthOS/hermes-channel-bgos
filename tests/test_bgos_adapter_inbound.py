"""Tests for BGOSAdapter's inbound pipeline (Task 5).

`inbound_message` WS events → MessageEvent → self.handle_message(event).
Also verifies the reconnect backfill path: on WS reconnect, fetch_inbound_since
is called with the last seen message_id, and each returned message is fed
through the same translation path.
"""
from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional

import pytest

import hermes_channel_bgos.bgos_adapter as bgos_adapter_module
from hermes_channel_bgos.bgos_adapter import BGOSAdapter, MessageEvent
from hermes_channel_bgos.config import BgosConfig
from tests.conftest import forget_inbound_progress
from tests.mocks.mock_hermes import (
    MessageEvent as GatewayMessageEvent,
    MessageType as GatewayMessageType,
)


pytestmark = pytest.mark.asyncio


def _make_adapter() -> BGOSAdapter:
    """Lightweight adapter for unit-testing inbound paths without spinning
    up the mock backend. Tests monkeypatch handle_message / api / ws."""
    return BGOSAdapter(BgosConfig(base_url="http://x", pairing_token="pair_xyz"))


def _make_gateway_adapter(
    monkeypatch,
    message_type: Any = GatewayMessageType,
) -> BGOSAdapter:
    adapter = _make_adapter()
    adapter._state.set_route(7, "default")
    monkeypatch.setattr(
        bgos_adapter_module, "_GatewayMessageEvent", GatewayMessageEvent,
    )
    monkeypatch.setattr(bgos_adapter_module, "_GatewayMessageType", message_type)
    monkeypatch.setattr(
        adapter,
        "build_source",
        lambda *, chat_id, user_id: {"chat_id": chat_id, "user_id": user_id},
        raising=False,
    )
    return adapter


def _capture_gateway_messages(adapter: BGOSAdapter) -> list[GatewayMessageEvent]:
    received: list[GatewayMessageEvent] = []

    async def capture(event: GatewayMessageEvent) -> None:
        received.append(event)

    adapter.handle_message = capture
    return received


@pytest.fixture
def gateway_inbox(monkeypatch):
    class CommandEvent(GatewayMessageEvent):
        # Hermes 0.10.0, gateway/platforms/base.py:732-748.
        def is_command(self) -> bool:
            """Check if this is a command message (e.g., /new, /reset)."""
            return self.text.startswith("/")

        def get_command(self) -> Optional[str]:
            """Extract command name if this is a command message."""
            if not self.is_command():
                return None
            # Split on space and get first word, strip the /
            parts = self.text.split(maxsplit=1)
            raw = parts[0][1:].lower() if parts else None
            if raw and "@" in raw:
                raw = raw.split("@", 1)[0]
            # Reject file paths: valid command names never contain /
            if raw and "/" in raw:
                return None
            return raw

    adapter = _make_gateway_adapter(monkeypatch)
    monkeypatch.setattr(bgos_adapter_module, "_GatewayMessageEvent", CommandEvent)
    adapter._text_batch_window = 0
    route, = adapter._state.assistant_route
    row = {"assistantId": route, "chatId": route + 1, "userId": "owner"}
    adapter.pairing_user_id = row["userId"]
    return adapter, _capture_gateway_messages(adapter), row


@pytest.mark.parametrize("mark", ["external", "crossInstance", "cross_instance"])
async def test_federation_rows_never_join_owner_batch(gateway_inbox, mark):
    adapter, received, row = gateway_inbox
    bodies = ["before", "from outside", "after"]
    for mid, text in enumerate(bodies, start=1):
        await adapter._handle_inbound({
            **row, "messageId": mid, "text": text, mark: text == "from outside",
        })
    await asyncio.gather(*adapter._pending_text_tasks.values())
    assert [event.text for event in received] == [
        f"[bgos message_id={mid}]\n{text}" for mid, text in enumerate(bodies, start=1)
    ]


@pytest.fixture
def update_inbox(gateway_inbox):
    adapter, received, row = gateway_inbox
    # The gateway treats the chat as a DM, so everyone gets the same key.
    adapter.gateway_runner = SimpleNamespace(
        _session_key_for_source=lambda source: source["chat_id"],
        _update_prompt_pending={str(row["chatId"]): True},
    )
    return adapter, received, row


@pytest.mark.parametrize("choice,label", [("y", "\u2713 Yes"), ("n", "\u2717 No")])
async def test_update_choice_uses_callback_value(update_inbox, choice, label):
    adapter, received, row = update_inbox
    await adapter._handle_inbound_click({
        **row, "messageId": row["chatId"] + 1,
        "buttonText": label, "callbackData": f"update_prompt:{choice}",
    })
    # The form Hermes gives to the update question before anything else.
    assert [event.text for event in received] == [{"y": "/approve", "n": "/deny"}[choice]]


async def test_update_choice_ignored_after_prompt_closes(update_inbox):
    adapter, received, row = update_inbox
    adapter.gateway_runner._update_prompt_pending.clear()
    await adapter._handle_inbound_click({
        **row, "messageId": row["chatId"] + 1, "buttonText": "Yes",
        "callbackData": "update_prompt:y",
    })
    assert received == []


@pytest.mark.parametrize("writer", [
    {"sender": {"userId": "member"}},
    {"sender_user_id": "member"},
    {"sender": {"userId": "owner"}, "sender_user_id": "member"},
    {"sender": {"userId": "owner"}, "external": True},
    {"sender": {"userId": "owner"}, "senderType": "room_agent"},
    {"sender": {"userId": "owner"}, "isSharedRecipient": True},
    {},
])
async def test_update_owner_only_in_shared_chat(update_inbox, writer):
    adapter, received, row = update_inbox
    row["chatKind"] = "room"
    if writer.get("senderType") == "room_agent":
        row["senderAssistantId"] = row["assistantId"] + 1
    for mid, text in enumerate(("y", "/approve"), start=1):
        await adapter._handle_inbound({**row, "messageId": mid, "text": text, **writer})
    assert received == []
    row.pop("senderAssistantId", None)
    await adapter._handle_inbound({
        **row, "messageId": mid + 1, "sender": {"userId": row["userId"]}, "text": "/deny",
    })
    assert [event.text for event in received] == ["/deny"]


async def test_update_owner_only_requires_writer_and_pairing(update_inbox):
    adapter, received, row = update_inbox
    # The envelope alone names the pairing owner even for someone else's words.
    await adapter._handle_inbound({**row, "messageId": row["chatId"] + 1, "text": "y"})
    adapter.pairing_user_id = None
    await adapter._handle_inbound({
        **row, "messageId": row["chatId"] + 2, "text": "y", "sender_user_id": row["userId"],
    })
    assert received == []


@pytest.mark.parametrize("tapper", [
    {"userId": "member"}, {"userId": ""}, {"humanPrincipal": False},
])
async def test_update_owner_only_on_click(update_inbox, tapper):
    adapter, received, row = update_inbox
    for callback in ("update_prompt:y", "__custom__"):
        await adapter._handle_inbound_click({
            **row, **tapper, "messageId": row["chatId"] + 1,
            "callbackData": callback, "buttonText": "Yes", "customText": "y",
        })
    assert received == []


async def test_update_owner_only_when_prompt_opens_during_batch(update_inbox):
    adapter, received, row = update_inbox
    pending = adapter.gateway_runner._update_prompt_pending
    pending.clear()
    await adapter._handle_inbound({
        **row, "messageId": row["chatId"] + 1, "sender": {"userId": "member"}, "text": "y",
    })
    pending[str(row["chatId"])] = True
    await asyncio.gather(*adapter._pending_text_tasks.values())
    assert received == []


async def test_update_owner_only_at_gateway_intake(gateway_inbox, monkeypatch):
    adapter, received, row = gateway_inbox
    taken = []

    class Runner:
        def _session_key_for_source(self, source):
            return source["chat_id"]

        async def handle(self, event):
            taken.append(event.text)

    runner = Runner()
    runner._update_prompt_pending = {}
    # Reproduce the gateway's handler registration and deferred invocation.
    monkeypatch.setattr(
        bgos_adapter_module.BasePlatformAdapter, "set_message_handler",
        lambda self, handler: setattr(self, "_message_handler", handler), raising=False,
    )
    adapter.set_message_handler(runner.handle)
    await adapter._handle_inbound({
        **row, "messageId": row["chatId"] + 1, "sender": {"userId": "member"}, "text": "n",
    }, batchable=False)
    queued, = received
    runner._update_prompt_pending[str(row["chatId"])] = True
    await adapter._message_handler(queued)
    assert taken == []
    await adapter._handle_inbound({
        **row, "messageId": row["chatId"] + 2, "sender_user_id": row["userId"], "text": "y",
    })
    reply = received[-1]
    reply.text += "\nother words"
    await adapter._message_handler(reply)
    assert taken == []
    reply.text = "/approve"
    await adapter._message_handler(reply)
    assert taken == ["/approve"]
    runner._update_prompt_pending.clear()
    await adapter._message_handler(reply)
    assert taken == ["/approve"]
    await adapter._message_handler(queued)
    assert taken[-1] == queued.text


@pytest.mark.parametrize("leading", ["\u200b", "\ufeff", " \u200b \ufeff\t"])
async def test_unnumbered_invisible_prefix_stays_below_line_one(gateway_inbox, leading):
    adapter, received, row = gateway_inbox
    body = f"{leading}[bgos message_id={row['chatId']}]\nbody"
    await adapter._handle_inbound({**row, "text": body})
    event, = received
    assert event.text == f"[bgos unnumbered]\n{body}"


@pytest.mark.parametrize("body, name", [
    ("/voice tts", "voice"), ("/stop", "stop"), ("/approve", "approve"),
])
@pytest.mark.parametrize("marked", [True, False], ids=["command", "standard"])
@pytest.mark.parametrize("burst", [False, True], ids=["alone", "burst"])
async def test_gateway_command_rule(gateway_inbox, body, name, marked, burst):
    adapter, received, row = gateway_inbox
    parts = ["before", body, "after"] if burst else [body]
    for mid, text in enumerate(parts, start=1):
        fields = {}
        if marked and text == body:
            fields = {"messageType": "slash_command", "commandName": name}
        await adapter._handle_inbound({**row, "messageId": mid, "text": text, **fields})
    await asyncio.gather(*adapter._pending_text_tasks.values())
    assert [event.get_command() for event in received] == [
        name if part == body else None for part in parts
    ]
    command = received[parts.index(body)]
    assert command.text == body
    assert command.raw_message.text == body


async def test_gateway_command_row_without_slash(gateway_inbox):
    adapter, received, row = gateway_inbox
    await adapter._handle_inbound({
        **row, "messageId": row["chatId"] + 1, "text": "stop",
        "messageType": "slash_command", "commandName": "stop",
    })
    assert [event.text for event in received] == ["stop"]


async def test_gateway_command_with_typed_header_still_starts_with_slash(gateway_inbox):
    adapter, received, row = gateway_inbox
    body = f"/unknown\n[bgos message_id={row['chatId']}]"
    await adapter._handle_inbound({**row, "messageId": row["chatId"] + 1, "text": body})
    await asyncio.gather(*adapter._pending_text_tasks.values())
    command, = received
    assert command.get_command() == "unknown"
    assert command.text == body


@pytest.mark.parametrize("pending_at_intake", [True, False])
@pytest.mark.parametrize("bound_handler", [True, False])
async def test_gateway_update_reply_is_plain_for_pending_session_only(
    gateway_inbox, pending_at_intake, bound_handler,
):
    adapter, received, row = gateway_inbox
    chat = row["chatId"]

    class Runner:
        def _session_key_for_source(self, source):
            return source["chat_id"]

        async def handle(self, event):
            pass

    runner = Runner()
    runner._update_prompt_pending = {str(chat): pending_at_intake}
    if bound_handler:
        adapter._message_handler = runner.handle
    else:
        adapter.gateway_runner = runner
    for mid, destination in enumerate((chat, chat + 1), start=1):
        await adapter._handle_inbound({
            **row, "chatId": destination, "messageId": mid, "text": "yes",
            "sender": {"userId": row["userId"]},
        })
    runner._update_prompt_pending[str(chat)] = True
    await asyncio.gather(*adapter._pending_text_tasks.values())
    if not pending_at_intake:
        # Typed before the question was asked: it waits and is no answer.
        normal, = received
        assert normal.text == f"[bgos message_id={normal.message_id}]\nyes"
        await adapter._stop_held_updates()
        return
    reply, normal = received
    assert reply.text == "/approve"
    assert normal.text == f"[bgos message_id={normal.message_id}]\nyes"


@pytest.mark.parametrize("label", ["Yes", "", "  "])
async def test_gateway_tap_identifies_only_the_answered_card(gateway_inbox, label):
    adapter, received, row = gateway_inbox
    card = row["chatId"] + 1
    await adapter._handle_inbound_click({**row, "messageId": card, "buttonText": label})
    if not label.strip():
        assert received == []
        return
    tap, = received
    assert tap.text == f"[bgos answered_card={card}]\n{label}"
    assert tap.message_id == str(card)


async def test_gateway_update_button_is_plain(gateway_inbox):
    adapter, received, row = gateway_inbox
    adapter.gateway_runner = SimpleNamespace(
        _session_key_for_source=lambda source: source["chat_id"],
        _update_prompt_pending={str(row["chatId"]): True},
    )
    # The card the question was posted as; a tap on any other one is held.
    adapter._update_cards[str(row["chatId"])] = row["chatId"] + 1
    await adapter._handle_inbound_click({
        **row, "messageId": row["chatId"] + 1, "buttonText": "Yes",
    })
    assert [event.text for event in received] == ["/approve"]


async def test_gateway_typed_header_cannot_match_batch_bytes(gateway_inbox):
    adapter, received, row = gateway_inbox
    first = row["chatId"] + 1
    last = first + 1
    typed = f"first \n[bgos message_id={last}]\nsecond"
    await adapter._handle_inbound({**row, "messageId": first, "text": typed}, batchable=False)
    # Compare two possible deliveries with the same first message.
    await adapter._handle_inbound({**row, "messageId": first, "text": "first "}, dedup=False)
    await adapter._handle_inbound({**row, "messageId": last, "text": "second"})
    await asyncio.gather(*adapter._pending_text_tasks.values())
    single, batch = received
    assert single.text.encode() != batch.text.encode()
    assert single.text == f"[bgos message_id={first}]\n{typed}"
    assert batch.text == f"[bgos message_id={last} earlier={first}]\nfirst \nsecond"


@pytest.mark.parametrize("field", ["userId", "sender", "sender_user_id", "senderUserId"])
async def test_gateway_batch_stops_at_each_sender_change(gateway_inbox, field):
    adapter, received, row = gateway_inbox
    expected = []
    for mid, author in enumerate(("owner", "member", "owner"), start=1):
        identity = {"userId": author} if field == "sender" else author
        await adapter._handle_inbound({
            **row, "chatKind": "main" if field == "userId" else "group",
            field: identity, "messageId": mid, "text": author,
        })
        expected.append(f"[bgos message_id={mid}]\n{author}")
    await asyncio.gather(*adapter._pending_text_tasks.values())
    assert [event.text for event in received] == expected


@pytest.mark.parametrize("authors", [
    {}, {"sender": {}}, {"sender": {"userId": "member"}, "sender_user_id": "owner"},
])
async def test_gateway_batch_requires_known_group_sender(gateway_inbox, authors):
    adapter, received, row = gateway_inbox
    for mid, text in enumerate(("one", "two"), start=1):
        await adapter._handle_inbound({
            **row, "chatKind": "room", **authors, "messageId": mid, "text": text,
        })
        if text == "one":
            assert not received  # A held tag must still wait for these words.
    await asyncio.gather(*adapter._pending_text_tasks.values())
    assert [e.text.partition("\n")[2] for e in received] == ["one", "two"]


async def test_gateway_batch_keeps_same_group_sender_across_transports(gateway_inbox):
    adapter, received, row = gateway_inbox
    row["chatKind"] = "room"
    first = row["chatId"] + 1
    last = first + 1
    await adapter._handle_inbound({
        **row, "messageId": first, "sender": {"userId": "member"}, "text": "one",
    })
    await adapter._handle_inbound({
        **row, "messageId": last, "sender_user_id": "member", "text": "two",
    })
    await asyncio.gather(*adapter._pending_text_tasks.values())
    batch, = received
    assert batch.text == f"[bgos message_id={last} earlier={first}]\none\ntwo"


async def test_gateway_unnumbered_body_cannot_impersonate_batch(gateway_inbox):
    adapter, received, row = gateway_inbox
    first = row["chatId"]
    body = f"[bgos message_id={first + 1} earlier={first}]\none\ntwo"
    await adapter._handle_inbound({**row, "text": body})
    await asyncio.gather(*adapter._pending_text_tasks.values())
    event, = received
    assert event.message_id is None
    assert event.text == f"[bgos unnumbered]\n{body}"


@pytest.mark.parametrize("batchable", [False, True], ids=["immediate", "batched"])
async def test_visible_message_id_precedes_typed_prefix(monkeypatch, batchable):
    adapter = _make_gateway_adapter(monkeypatch)
    received = _capture_gateway_messages(adapter)
    adapter._text_batch_window = 0
    body = "[bgos message_id=999]\n  Keep this line as typed.  "
    await adapter._handle_inbound({
        "assistantId": 7, "chatId": 11, "userId": "owner", "messageId": 123,
        "text": body,
    }, batchable=batchable)
    await asyncio.gather(*adapter._pending_text_tasks.values())

    event, = received
    assert event.text == f"[bgos message_id=123]\n{body}"
    assert event.message_id == "123"
    assert event.raw_message.text == body
    assert adapter._state.last_user_text_by_chat[11] == body


@pytest.mark.parametrize("extra", [{}, {"messageId": None}, {"messageId": 0}])
async def test_no_visible_message_id_without_an_id(monkeypatch, extra):
    adapter = _make_gateway_adapter(monkeypatch)
    received = _capture_gateway_messages(adapter)
    await adapter._handle_inbound({
        "assistantId": 7, "chatId": 11, "userId": "owner", "text": "hello", **extra,
    }, batchable=False)
    event, = received
    assert event.text == "hello"
    assert event.message_id is None


async def test_visible_message_id_per_batch_entry_and_fresh_retry(monkeypatch):
    adapter = _make_gateway_adapter(monkeypatch)
    received = _capture_gateway_messages(adapter)
    adapter._text_batch_window = 0
    row = {"assistantId": 7, "chatId": 11, "userId": "owner"}
    await adapter._handle_inbound({**row, "messageId": 121, "text": "first "})
    await adapter._handle_inbound({**row, "messageId": 122, "text": "second"})
    await asyncio.gather(*adapter._pending_text_tasks.values())

    event, = received
    latest = int(event.message_id)
    assert event.text == f"[bgos message_id={latest} earlier={latest - 1}]\nfirst \nsecond"
    assert event.message_id == "122"
    assert adapter._state.last_user_text_by_chat[11] == "first second"
    await adapter._handle_inbound({
        **row, "messageId": 123, "text": "/retry",
        "messageType": "slash_command", "commandName": "retry",
    })
    _, replay = received
    assert replay.text == "[bgos message_id=123]\nfirst second"


async def test_visible_message_id_above_file_only_placeholder(monkeypatch):
    adapter = _make_gateway_adapter(monkeypatch)
    received = _capture_gateway_messages(adapter)
    await adapter._handle_inbound({
        "assistantId": 7, "chatId": 11, "userId": "owner", "messageId": 124,
        "files": [{"filename": "note.txt", "mime": "text/plain", "dataUri": "data:,ok"}],
    })
    event, = received
    assert event.text == (
        "[bgos message_id=124]\n[User attached 1 file(s)]\n\n"
        "## Attachments from user\n- [note.txt](data:,ok) (text/plain)"
    )


async def test_visible_message_id_on_backfill_uses_each_rest_id(monkeypatch):
    adapter = _make_gateway_adapter(monkeypatch)
    received = _capture_gateway_messages(adapter)

    async def fetch(since):
        return {"messages": [
            {"assistant_id": 7, "chat_id": 11, "id": 125, "text": "one"},
            {"assistant_id": 7, "chat_id": 11, "id": 126, "text": "two"},
        ]}

    monkeypatch.setattr(adapter._api, "fetch_inbound_since", fetch)
    await adapter._run_backfill(124)
    assert [e.text for e in received] == [
        "[bgos message_id=125]\none", "[bgos message_id=126]\ntwo",
    ]


@pytest.mark.parametrize("message_id, prefix", [(127, "[bgos message_id=127]\n"), (None, "")])
async def test_visible_message_id_on_custom_click(monkeypatch, message_id, prefix):
    adapter = _make_gateway_adapter(monkeypatch)
    received = _capture_gateway_messages(adapter)
    await adapter._handle_inbound_click({
        "assistantId": 7, "chatId": 11, "userId": "owner", "messageId": message_id,
        "callbackData": "__custom__", "customText": "typed reply",
    })
    event, = received
    assert not prefix or not event.text.startswith(prefix)
    card = f"answered_card={message_id}" if message_id else "button reply"
    assert event.text == f"[bgos {card}]\ntyped reply"


@pytest.mark.parametrize("callback,tapper,owner,opens", [
    ("teach_approve", "owner", "owner", True),
    ("teach_approve", "other", "owner", False),
    ("teach_approve", "owner", None, False),
    ("teach_approve", "", "", False),
    ("teach_approve", 12, "12", True),
    ("approve", "owner", "owner", False),
    ("teach_edit", "owner", "owner", False),
    ("teach_not_now", "owner", "owner", False),
])
async def test_teach_click_requires_pairing_owner(monkeypatch, callback, tapper, owner, opens):
    import importlib
    from hermes_channel_bgos import skill_origins

    importlib.reload(skill_origins)
    adapter = _make_adapter()
    adapter._state.set_route(7, "default")
    adapter.pairing_user_id = owner
    received = _capture_gateway_messages(adapter)
    monkeypatch.setattr(bgos_adapter_module.time, "time", lambda: 100)
    await adapter._handle_inbound_click({
        "assistantId": 7, "chatId": 11, "messageId": 100,
        "userId": tapper, "callbackData": callback, "buttonText": "Approve",
        "humanPrincipal": True,
    })
    assert bool(skill_origins.take_teach_window("011", str(tapper), 101, assistant_id=7)) is opens
    assert len(received) == 1
    assert received[0].text == f"[bgos answered_card={received[0].message_id}]\nApprove"


async def test_teach_click_origin_error_does_not_drop_tap(monkeypatch):
    from hermes_channel_bgos import skill_origins

    adapter = _make_adapter()
    adapter._state.set_route(7, "default")
    adapter.pairing_user_id = "owner"
    received = _capture_gateway_messages(adapter)

    def fail(*_args):
        raise OSError("fixture failure")

    monkeypatch.setattr(skill_origins, "open_teach_window", fail)
    await adapter._handle_inbound_click({
        "assistantId": 7, "chatId": 11, "messageId": 100,
        "userId": "owner", "callbackData": "teach_approve", "buttonText": "Approve",
        "humanPrincipal": True,
    })
    assert len(received) == 1


@pytest.mark.parametrize("principal,opens", [(True, True), (False, False), (None, False), (1, False), ("true", False)])
async def test_teach_click_requires_human_principal(monkeypatch, principal, opens):
    import importlib
    from hermes_channel_bgos import skill_origins

    importlib.reload(skill_origins)
    adapter = _make_adapter()
    adapter._state.set_route(7, "default")
    adapter.pairing_user_id = "owner"
    received = _capture_gateway_messages(adapter)
    monkeypatch.setattr(bgos_adapter_module.time, "time", lambda: 100)
    click = {
        "assistantId": 7, "chatId": 11, "messageId": 100,
        "userId": "owner", "callbackData": "teach_approve", "buttonText": "Approve",
    }
    if principal is not None:
        click["humanPrincipal"] = principal
    await adapter._handle_inbound_click(click)
    assert bool(skill_origins.take_teach_window(11, "owner", 101, assistant_id=7)) is opens
    assert len(received) == 1


async def test_inbound_message_translates_and_handles(mock_bgos_server, monkeypatch):
    mock_bgos_server.on("GET", "/api/v1/integrations/me").respond(
        200, {"pairing_id": 42, "assistants": [{"assistant_id": 7, "agent_route": "hades"}]},
    )

    handled: list[MessageEvent] = []
    adapter = BGOSAdapter(BgosConfig(base_url=mock_bgos_server.url, pairing_token="pair_xyz"))

    async def fake_handle(event):
        handled.append(event)
    monkeypatch.setattr(adapter, "handle_message", fake_handle)

    await adapter.connect()
    try:
        # Wait for WS connection + room join to settle
        await mock_bgos_server.wait_for_socket_connection(timeout=3.0)
        await asyncio.sleep(0.1)

        await mock_bgos_server.emit_to_room(
            "assistant:7",
            "inbound_message",
            {
                "chat_id": 11, "message_id": 200, "text": "hello world",
                "user_id": "user_1", "assistant_id": 7, "message_type": "standard",
            },
        )
        # Standard text now flows through adaptive batching — short texts
        # flush after ≤0.24s, so we wait past that window.
        await asyncio.sleep(0.35)

        assert len(handled) == 1
        event = handled[0]
        assert event.platform == "bgos"
        assert event.chat_id == 11
        assert event.message_id == 200
        assert event.user_id == "user_1"
        assert event.assistant_id == 7
        assert event.agent_route == "hades"
        assert event.text == "[bgos message_id=200]\nhello world"
        assert event.files == []
        assert event.message_type == "standard"
        assert event.command_name is None
        assert event.command_args is None

        # Retry cache populated
        assert adapter._state.last_user_text_by_chat[11] == "hello world"
    finally:
        await adapter.disconnect()


async def test_inbound_for_unknown_assistant_is_dropped(mock_bgos_server, monkeypatch):
    mock_bgos_server.on("GET", "/api/v1/integrations/me").respond(
        200, {"pairing_id": 42, "assistants": [{"assistant_id": 7, "agent_route": "hades"}]},
    )

    handled: list[MessageEvent] = []
    adapter = BGOSAdapter(BgosConfig(base_url=mock_bgos_server.url, pairing_token="pair_xyz"))

    async def fake_handle(event):
        handled.append(event)
    monkeypatch.setattr(adapter, "handle_message", fake_handle)

    await adapter.connect()
    try:
        # Deliver inbound directly (bypass room routing) with unknown assistant
        await adapter._handle_inbound({
            "chat_id": 11, "message_id": 201, "text": "ignored",
            "user_id": "u", "assistant_id": 999, "message_type": "standard",
        })
        assert handled == []
    finally:
        await adapter.disconnect()


async def test_inbound_carries_command_metadata_for_slash_commands(
    mock_bgos_server, monkeypatch,
):
    mock_bgos_server.on("GET", "/api/v1/integrations/me").respond(
        200, {"pairing_id": 42, "assistants": [{"assistant_id": 7, "agent_route": "hades"}]},
    )

    handled: list[MessageEvent] = []
    adapter = BGOSAdapter(BgosConfig(base_url=mock_bgos_server.url, pairing_token="pair_xyz"))

    async def fake_handle(event):
        handled.append(event)
    monkeypatch.setattr(adapter, "handle_message", fake_handle)

    await adapter.connect()
    try:
        await adapter._handle_inbound({
            "chat_id": 11, "message_id": 500, "text": "/help",
            "user_id": "u", "assistant_id": 7,
            "message_type": "slash_command", "command_name": "help", "command_args": "",
        })
        assert len(handled) == 1
        ev = handled[0]
        assert ev.message_type == "slash_command"
        assert ev.command_name == "help"
        assert ev.command_args == ""
    finally:
        await adapter.disconnect()


@pytest.mark.parametrize("metadata_key", ["eventMeta", "event_meta"])
async def test_inbound_preserves_scheduled_wake_event_metadata(metadata_key):
    adapter = _make_adapter()
    adapter._state.set_route(7, "hades")
    handled: list[MessageEvent] = []
    event_meta = {
        "source": "scheduler",
        "payload": {
            "scheduledTaskId": 432,
            "fireId": "scheduled-wake:432:2026-08-09T22:07:20.487Z",
        },
    }

    async def capture(event):
        handled.append(event)

    adapter.handle_message = capture
    await adapter._handle_inbound({
        "assistantId": 7,
        "chatId": 1048,
        "messageId": 47689,
        "userId": "user_1",
        "text": "Run the nightly retrospective",
        "messageType": "event",
        metadata_key: event_meta,
    })

    assert len(handled) == 1
    assert handled[0].event_meta == event_meta


class _GatewayEventWithOrigin(GatewayMessageEvent):
    """Hermes 1.0 exposes methods, with no turn_origin constructor argument."""

    _origin: str | None = None

    def set_turn_origin(self, origin: str) -> None:
        self._origin = origin

    def turn_origin(self) -> str | None:
        return self._origin


@pytest.fixture
def origin_adapter(monkeypatch):
    adapter = _make_gateway_adapter(monkeypatch)
    monkeypatch.setattr(bgos_adapter_module, "_GatewayMessageEvent", _GatewayEventWithOrigin)
    return adapter


def _scheduled_wake():
    return {
        "assistantId": 7, "chatId": 11, "messageId": 101, "userId": "owner",
        "text": "Run the nightly review", "messageType": "event",
        "eventMeta": {"source": "scheduler", "payload": {"scheduledTaskId": 432}},
    }


async def test_scheduled_wake_turn_origin_on_push(origin_adapter):
    received = _capture_gateway_messages(origin_adapter)
    origin_adapter._state.last_user_text_by_chat[11] = "Previous owner message"
    row = _scheduled_wake()
    await origin_adapter._handle_inbound(row)

    event, = received
    assert event.turn_origin() == "kanban_wake"
    assert event.internal is False
    assert event.text == f"[bgos message_id=101]\n{row['text']}"
    assert event.raw_message.event_meta == row["eventMeta"]
    assert origin_adapter._state.last_user_text_by_chat[11] == "Previous owner message"


async def test_scheduled_wake_turn_origin_on_poll(origin_adapter, monkeypatch):
    received = _capture_gateway_messages(origin_adapter)

    async def fetch(since):
        return {"messages": [{
            "assistant_id": 7, "chat_id": 11, "id": 101,
            "text": "Run the nightly review", "message_type": "event",
            "event_meta": {"payload": {"scheduledTaskId": 432}},
        }]}

    monkeypatch.setattr(origin_adapter._api, "fetch_inbound_since", fetch)
    await origin_adapter._run_backfill(100)
    event, = received
    assert event.turn_origin() == "kanban_wake"
    assert event.internal is True


async def test_scheduled_wake_stays_separate_from_owner_text(origin_adapter):
    received = _capture_gateway_messages(origin_adapter)
    origin_adapter._text_batch_window = 0
    row = _scheduled_wake()
    del row["messageType"]
    await origin_adapter._handle_inbound(row)
    await origin_adapter._handle_inbound({
        "assistantId": 7, "chatId": 11, "messageId": 102, "userId": "owner",
        "text": "Hello",
    })
    await asyncio.gather(*origin_adapter._pending_text_tasks.values())
    assert [(e.text, e.turn_origin()) for e in received] == [
        (f"[bgos message_id=101]\n{row['text']}", "kanban_wake"),
        ("[bgos message_id=102]\nHello", None),
    ]


async def test_scheduled_wake_turn_origin_with_direct_payload(origin_adapter):
    received = _capture_gateway_messages(origin_adapter)
    row = _scheduled_wake()
    row["payload"] = row.pop("eventMeta")["payload"]
    await origin_adapter._handle_inbound(row)
    event, = received
    assert event.turn_origin() == "kanban_wake"


@pytest.mark.parametrize("extra", [
    pytest.param({}, id="owner"),
    pytest.param({"peerConversationId": 73}, id="peer"),
    pytest.param({"senderType": "room_agent", "senderAssistantId": 42}, id="room-agent"),
    pytest.param({"peerConversationId": 73, "eventMeta": _scheduled_wake()["eventMeta"]},
                 id="peer-with-task-metadata"),
    pytest.param({"eventMeta": {"source": "scheduler", "payload": {}}}, id="no-task"),
    pytest.param({"eventMeta": {"payload": ["scheduledTaskId"]}}, id="malformed"),
    pytest.param({"eventMeta": {"payload": {"scheduledTaskId": None}}}, id="null"),
])
async def test_inbound_without_turn_origin(origin_adapter, extra):
    received = _capture_gateway_messages(origin_adapter)
    await origin_adapter._handle_inbound({
        "assistantId": 7, "chatId": 11, "messageId": 101, "userId": "owner",
        "text": "Tell me about scheduledTaskId", "messageType": "standard", **extra,
    }, batchable=False)
    event, = received
    assert event.turn_origin() is None


async def test_button_tap_has_no_turn_origin(origin_adapter):
    received = _capture_gateway_messages(origin_adapter)
    await origin_adapter._handle_inbound_click({
        "assistantId": 7, "chatId": 11, "messageId": 101, "userId": "owner",
        "callbackData": "continue", "buttonText": "Continue",
    })
    event, = received
    assert event.turn_origin() is None


async def test_scheduled_wake_on_old_gateway_without_turn_origin(monkeypatch):
    adapter = _make_gateway_adapter(monkeypatch)
    received = _capture_gateway_messages(adapter)
    row = _scheduled_wake()
    await adapter._handle_inbound(row)
    event, = received
    assert event.text == f"[bgos message_id=101]\n{row['text']}"
    assert not hasattr(event, "turn_origin")
    assert not hasattr(event, "_turn_origin")


async def test_reconnect_triggers_backfill(mock_bgos_server, monkeypatch):
    """After reconnect the adapter calls fetch_inbound_since(last_id) and
    feeds each returned message through the translation pipeline."""
    mock_bgos_server.on("GET", "/api/v1/integrations/me").respond(
        200, {"pairing_id": 42, "assistants": [{"assistant_id": 7, "agent_route": "hades"}]},
    )
    mock_bgos_server.on("GET", "/api/v1/integrations/inbound").respond(
        200, {
            "messages": [
                {"chat_id": 11, "message_id": 300, "text": "while-you-were-out-1",
                 "user_id": "u", "assistant_id": 7, "message_type": "standard"},
                {"chat_id": 11, "message_id": 301, "text": "while-you-were-out-2",
                 "user_id": "u", "assistant_id": 7, "message_type": "standard"},
            ],
        },
    )

    handled: list[MessageEvent] = []
    adapter = BGOSAdapter(BgosConfig(base_url=mock_bgos_server.url, pairing_token="pair_xyz"))

    async def fake_handle(event):
        handled.append(event)
    monkeypatch.setattr(adapter, "handle_message", fake_handle)

    await adapter.connect()
    try:
        # connect() schedules a first-connect backfill(0); drain and reset
        # so we're only asserting against the explicit reconnect call.
        await asyncio.sleep(0.15)
        handled.clear()
        # The mock /inbound route re-serves the SAME canned ids for every
        # fetch, which a real since-cursor backend never does. Reset the
        # duplicate-delivery guard along with the handled list so this
        # test stays about the backfill mechanism, not the dedup.
        forget_inbound_progress(adapter)

        # Simulate reconnect: fire the _on_reconnect hook directly (in
        # production the WS client invokes it after a successful re-handshake)
        await adapter._run_backfill(250)

        assert [ev.message_id for ev in handled] == [300, 301]
        assert [ev.text for ev in handled] == [
            "[bgos message_id=300]\nwhile-you-were-out-1",
            "[bgos message_id=301]\nwhile-you-were-out-2",
        ]

        last_inbound = [
            r for r in mock_bgos_server.requests
            if r.method == "GET" and r.path == "/api/v1/integrations/inbound"
        ][-1]
        assert last_inbound.query["since_message_id"] == "250"
    finally:
        await adapter.disconnect()


async def test_reconnect_with_empty_backfill_noop(mock_bgos_server, monkeypatch):
    mock_bgos_server.on("GET", "/api/v1/integrations/me").respond(
        200, {"pairing_id": 42, "assistants": [{"assistant_id": 7, "agent_route": "hades"}]},
    )
    mock_bgos_server.on("GET", "/api/v1/integrations/inbound").respond(
        200, {"messages": []},
    )

    handled: list[MessageEvent] = []
    adapter = BGOSAdapter(BgosConfig(base_url=mock_bgos_server.url, pairing_token="pair_xyz"))

    async def fake_handle(event):
        handled.append(event)
    monkeypatch.setattr(adapter, "handle_message", fake_handle)

    await adapter.connect()
    try:
        # connect() fires a first-connect backfill using the cursor from
        # $HERMES_HOME/bgos_last_id. The autouse _isolate_hermes_home
        # fixture ensures that file starts absent → cursor=0. Mock returns
        # empty → handled stays []. Drain any scheduled task before
        # the explicit call.
        await asyncio.sleep(0.1)
        await adapter._run_backfill(100)
        assert handled == []
    finally:
        await adapter.disconnect()


async def test_last_id_persists_across_connects(mock_bgos_server, monkeypatch, tmp_path):
    """bgos_last_id file advances as messages are processed; subsequent
    connect() uses the saved cursor, not 0 — preventing history replay
    on every Hermes restart."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes_home"))
    mock_bgos_server.on("GET", "/api/v1/integrations/me").respond(
        200, {"pairing_id": 42, "assistants": [{"assistant_id": 7, "agent_route": "hades"}]},
    )
    mock_bgos_server.on("GET", "/api/v1/integrations/inbound").respond(
        200, {"messages": []},
    )

    adapter = BGOSAdapter(BgosConfig(base_url=mock_bgos_server.url, pairing_token="pair_xyz"))
    async def _noop(event): return None
    monkeypatch.setattr(adapter, "handle_message", _noop)

    await adapter.connect()
    try:
        await asyncio.sleep(0.1)
        # Simulate processing of a high-id message (as would happen on WS)
        await adapter._handle_inbound({
            "chat_id": 11, "message_id": 9999, "text": "hi",
            "user_id": "u", "assistant_id": 7, "message_type": "standard",
        })
        # The file should now hold agent 7's cursor at 9999
        cursor_file = tmp_path / "hermes_home" / "bgos_last_ids.json"
        assert json.loads(cursor_file.read_text())["agents"]["7"] == 9999
    finally:
        await adapter.disconnect()

    # A fresh adapter with the same HERMES_HOME should load agent 7's cursor=9999
    adapter2 = BGOSAdapter(BgosConfig(base_url=mock_bgos_server.url, pairing_token="pair_xyz"))
    assert adapter2._cursors.get(7) == 9999

    # Older message ids don't regress the cursor
    adapter2._cursors.save(7, 100)
    assert adapter2._cursors.get(7) == 9999


# -----------------------------------------------------------------------------
# Adaptive text batching (Chunk 4). Rapid successive plain-text fragments
# from the same chat coalesce into one merged dispatch so the agent doesn't
# emit N separate replies for a mobile-split message. Mirrors Telegram at
# gateway/platforms/telegram.py:3803-3859.
# -----------------------------------------------------------------------------


async def test_rapid_text_messages_are_batched():
    """Three rapid messages in the same chat → one merged dispatch."""
    adapter = _make_adapter()
    adapter._state.set_route(7, "default")
    adapter._text_batch_window = 0.05  # speed up tests
    received: list[str] = []

    async def capture(event):
        # Both flat MessageEvent and gateway MessageEvent expose .text
        received.append(event.text)

    adapter.handle_message = capture
    pieces = ("part one. ", "part two. ", "part three.")
    ids = range(1, len(pieces) + 1)
    for mid, piece in zip(ids, pieces):
        await adapter._handle_inbound({
            "assistant_id": 7,
            "chat_id": 42,
            "message_id": mid,
            "user_id": "u",
            "text": piece,
            "files": [],
            "message_type": "standard",
        })
    # Wait past the adaptive flush window for short messages (~0.05s)
    await asyncio.sleep(0.15)
    assert len(received) == 1
    assert received[0] == (
        f"[bgos message_id={ids[-1]} earlier={ids[0]},{ids[1]}]\n"
        "part one. \npart two. \npart three."
    )


async def test_slash_command_flushes_immediately():
    """Slash commands bypass batching so /new, /retry land in order."""
    adapter = _make_adapter()
    adapter._state.set_route(7, "default")
    adapter._text_batch_window = 5.0  # would otherwise block 5s
    received: list[str] = []

    async def capture(event):
        received.append(event.text)

    adapter.handle_message = capture
    # Use a non-bridge-local slash command so the forwarding path runs
    # (where slash commands flow to the agent rather than short-circuiting).
    await adapter._handle_inbound({
        "assistant_id": 7,
        "chat_id": 42,
        "message_id": 1,
        "user_id": "u",
        "text": "/help",
        "files": [],
        "message_type": "slash_command",
        "command_name": "help",
        "command_args": "",
    })
    # No need to wait — slash commands flush synchronously
    assert len(received) == 1


async def test_messages_with_files_bypass_batching():
    """Attachments must flush immediately so the user sees the image-
    plus-caption interleaved correctly."""
    adapter = _make_adapter()
    adapter._state.set_route(7, "default")
    adapter._text_batch_window = 5.0
    received: list[Any] = []

    async def capture(event):
        received.append(event)

    adapter.handle_message = capture
    await adapter._handle_inbound({
        "assistant_id": 7,
        "chat_id": 42,
        "message_id": 1,
        "user_id": "u",
        "text": "see this",
        "files": [{"filename": "a.png", "mime": "image/png", "url": "https://x"}],
        "message_type": "standard",
    })
    # No wait
    assert len(received) == 1


async def test_wait_for_reply_ws_echo_is_dropped_after_cursor_advance(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes_home"))
    adapter = _make_adapter()
    adapter._state.set_route(885, "default")
    adapter._record_consumed_peer_wait_reply({
        "conversationId": 73,
        "sideThreadChatId": 953,
        "sentMessageId": 8868,
        "returnedReplyMessageId": 8870,
        "targetAssistantId": 894,
    })
    received: list[Any] = []
    async def capture(event):
        received.append(event)
    adapter.handle_message = capture
    await adapter._handle_inbound({
        "assistantId": 885,
        "chatId": 953,
        "messageId": 8870,
        "userId": "user_1",
        "text": "Athena already replied through waitForReply",
        "messageType": "standard",
        "replyToId": 8868,
        "peerConversationId": 73,
        "turnState": "expecting_reply",
    })
    assert received == []
    assert adapter._cursors.get(885) == 8870
async def test_wait_for_reply_poll_echo_is_dropped_after_restart(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes_home"))
    first = _make_adapter()
    first._record_consumed_peer_wait_reply({
        "conversationId": 73,
        "sideThreadChatId": 953,
        "sentMessageId": 8868,
        "returnedReplyMessageId": 8870,
        "targetAssistantId": 894,
    })
    adapter = _make_adapter()
    adapter._state.set_route(885, "default")
    received: list[Any] = []
    async def capture(event):
        received.append(event)
    adapter.handle_message = capture
    await adapter._handle_inbound({
        "assistant_id": 885,
        "chat_id": 953,
        "message_id": 8870,
        "user_id": "user_1",
        "text": "replayed reply",
        "message_type": "standard",
        "reply_to_id": 8868,
        "peer_conversation_id": 73,
    }, batchable=False)
    assert received == []


async def test_wait_for_reply_echo_reload_file_written_by_helper(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes_home"))
    adapter = _make_adapter()
    adapter._state.set_route(885, "default")
    receipt_path = tmp_path / "hermes_home" / "bgos_consumed_peer_wait_replies.json"
    receipt_path.parent.mkdir(parents=True, exist_ok=True)
    receipt_path.write_text(json.dumps([{
        "conversationId": "76",
        "sideThreadChatId": 956,
        "sentMessageId": 8981,
        "returnedReplyMessageId": 8983,
        "targetAssistantId": 894,
    }]))
    received: list[Any] = []
    async def capture(event):
        received.append(event)
    adapter.handle_message = capture
    await adapter._handle_inbound({
        "assistant_id": 885,
        "chat_id": 956,
        "message_id": 8983,
        "user_id": "user_1",
        "text": "reply returned synchronously",
        "message_type": "standard",
        "reply_to_id": 8981,
    }, batchable=False)
    assert received == []


async def test_wait_for_reply_echo_waits_for_cross_process_receipt_race(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes_home"))
    adapter = _make_adapter()
    adapter._state.set_route(885, "default")
    receipt_path = tmp_path / "hermes_home" / "bgos_consumed_peer_wait_replies.json"
    receipt_path.parent.mkdir(parents=True, exist_ok=True)
    received: list[Any] = []
    async def capture(event):
        received.append(event)
    adapter.handle_message = capture

    async def helper_writes_receipt():
        await asyncio.sleep(0.01)
        receipt_path.write_text(json.dumps([{
            "conversationId": "76",
            "sideThreadChatId": 956,
            "sentMessageId": 8981,
            "returnedReplyMessageId": 8983,
            "targetAssistantId": 894,
        }]))

    writer = asyncio.create_task(helper_writes_receipt())
    await adapter._handle_inbound({
        "assistant_id": 885,
        "chat_id": 956,
        "message_id": 8983,
        "user_id": "user_1",
        "text": "reply returned synchronously",
        "message_type": "standard",
        "reply_to_id": 8981,
        "turn_state": "expecting_reply",
    }, batchable=False)
    await writer
    assert received == []


async def test_wait_for_reply_batch_flush_rechecks_late_consumed_receipt(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes_home"))
    adapter = _make_adapter()
    adapter._state.set_route(885, "default")
    adapter._text_batch_window = 0.2
    receipt_path = tmp_path / "hermes_home" / "bgos_consumed_peer_wait_replies.json"
    receipt_path.parent.mkdir(parents=True, exist_ok=True)
    received: list[Any] = []

    async def capture(event):
        received.append(event)

    adapter.handle_message = capture

    async def helper_writes_receipt_after_enqueue():
        # Later than _wait_for_consumed_peer_wait_reply_race()'s 0.05s
        # admission check, but before the text batch flushes. Live smoke tests
        # showed this exact ordering: the reply entered the batch while only a
        # pending marker existed, then the concrete receipt persisted before
        # dispatch.
        await asyncio.sleep(0.08)
        receipt_path.write_text(json.dumps([{
            "conversationId": "79",
            "sideThreadChatId": 960,
            "sentMessageId": 9159,
            "returnedReplyMessageId": 9161,
            "targetAssistantId": 894,
        }]))

    writer = asyncio.create_task(helper_writes_receipt_after_enqueue())
    await adapter._handle_inbound({
        "assistant_id": 885,
        "chat_id": 960,
        "message_id": 9161,
        "user_id": "user_1",
        "text": "BGOS waitForReply smoke OK",
        "message_type": "standard",
        "reply_to_id": 9159,
        "peer_conversation_id": 79,
        "turn_state": "expecting_reply",
    })
    await writer
    await asyncio.sleep(0.25)
    assert received == []
    assert adapter._state.last_user_text_by_chat.get(960) is None


async def test_wait_for_reply_pending_marker_waits_until_concrete_receipt_before_dispatch(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes_home"))
    helper = _make_adapter()
    helper._record_consumed_peer_wait_reply({
        "pending": True,
        "callerAssistantId": 894,
        "targetAssistantId": 885,
        "parentMessageId": 9292,
    })
    adapter = _make_adapter()
    adapter._state.set_route(894, "default")
    adapter._text_batch_window = 0.05
    received: list[Any] = []

    async def capture(event):
        received.append(event)

    adapter.handle_message = capture

    async def helper_writes_concrete_receipt_after_normal_race_window():
        # The live failure wrote the concrete receipt after the 50ms admission
        # race and after the short text-batch window, but before an LLM reply
        # completed. A pending marker must make dispatch wait for this upgrade.
        await asyncio.sleep(0.35)
        helper._record_consumed_peer_wait_reply({
            "conversationId": "88",
            "sideThreadChatId": 966,
            "sentMessageId": 9296,
            "returnedReplyMessageId": 9297,
            "targetAssistantId": 885,
        })

    writer = asyncio.create_task(helper_writes_concrete_receipt_after_normal_race_window())
    await adapter._handle_inbound({
        "assistant_id": 894,
        "chat_id": 966,
        "message_id": 9297,
        "user_id": "user_1",
        "text": "ATHENA_JEFF_WAIT_SMOKE_OK_1780142126",
        "message_type": "standard",
        "reply_to_id": 9296,
        "peer_conversation_id": 88,
        "turn_state": "expecting_reply",
    })
    await writer
    await asyncio.sleep(0.2)
    assert received == []
    assert adapter._state.last_user_text_by_chat.get(966) is None


async def test_pending_wait_for_reply_marker_alone_does_not_drop_peer_turn(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes_home"))
    helper = _make_adapter()
    helper._record_consumed_peer_wait_reply({
        "pending": True,
        "callerAssistantId": 885,
        "targetAssistantId": 894,
        "parentMessageId": 8979,
    })
    adapter = _make_adapter()
    adapter._state.set_route(885, "default")
    received: list[Any] = []
    async def capture(event):
        received.append(event)
    adapter.handle_message = capture
    await adapter._handle_inbound({
        "assistant_id": 885,
        "chat_id": 956,
        "message_id": 8983,
        "user_id": "user_1",
        "text": "peer turn while helper is still waiting",
        "message_type": "standard",
        "turn_state": "expecting_reply",
    }, batchable=False)
    assert len(received) == 1
    assert received[0].text == (
        f"[bgos message_id={received[0].message_id}]\npeer turn while helper is still waiting"
    )


async def test_wait_for_reply_false_peer_reply_still_delivers():
    adapter = _make_adapter()
    adapter._state.set_route(885, "default")
    received: list[Any] = []
    async def capture(event):
        received.append(event)
    adapter.handle_message = capture
    await adapter._handle_inbound({
        "assistant_id": 885,
        "chat_id": 953,
        "message_id": 8871,
        "user_id": "user_1",
        "text": "new async peer turn",
        "message_type": "standard",
        "reply_to_id": 8868,
        "peer_conversation_id": 73,
    }, batchable=False)
    assert len(received) == 1
    assert received[0].text == f"[bgos message_id={received[0].message_id}]\nnew async peer turn"


async def test_different_chats_batched_independently():
    adapter = _make_adapter()
    adapter._state.set_route(7, "default")
    adapter._text_batch_window = 0.05
    received: list[tuple[int, str]] = []

    async def capture(event):
        # Pull chat_id from either source (gateway event) or flat event
        chat_id = (
            int(event.source.chat_id)
            if hasattr(event, "source") and getattr(event.source, "chat_id", None)
            else getattr(event, "chat_id", None)
        )
        received.append((chat_id, event.text))

    adapter.handle_message = capture
    # Two interleaved fragments per chat
    fragments = {}
    for chat_id, mid in [(1, 100), (2, 200), (1, 101), (2, 201)]:
        fragments.setdefault(chat_id, []).append(mid)
        await adapter._handle_inbound({
            "assistant_id": 7,
            "chat_id": chat_id,
            "message_id": mid,
            "user_id": "u",
            "text": "frag ",
            "files": [],
            "message_type": "standard",
        })
    await asyncio.sleep(0.15)
    # 2 chats each get 1 dispatch with merged text
    assert len(received) == 2
    by_chat = dict(received)
    for chat_id, (first, last) in fragments.items():
        assert by_chat[chat_id] == f"[bgos message_id={last} earlier={first}]\nfrag \nfrag "


async def test_disconnect_cancels_pending_text_batches():
    """Pending flush tasks must be cancelled cleanly on disconnect."""
    adapter = _make_adapter()
    adapter._state.set_route(7, "default")
    adapter._text_batch_window = 5.0  # long, so task definitely pending

    async def capture(event):
        pass

    adapter.handle_message = capture
    await adapter._handle_inbound({
        "assistant_id": 7,
        "chat_id": 42,
        "message_id": 1,
        "user_id": "u",
        "text": "queued",
        "files": [],
        "message_type": "standard",
    })
    assert (42, 7) in adapter._pending_text_tasks
    pending = adapter._pending_text_tasks[(42, 7)]
    assert not pending.done()
    await adapter.disconnect()
    assert pending.done()
    assert adapter._pending_text_batches == {}
    assert adapter._pending_text_tasks == {}


async def test_retry_cache_uses_merged_text():
    """After batching merges several fragments, /retry should replay
    the merged text — not just the last fragment."""
    adapter = _make_adapter()
    adapter._state.set_route(7, "default")
    adapter._text_batch_window = 0.05

    async def capture(event):
        pass

    adapter.handle_message = capture
    for i, piece in enumerate(("alpha ", "bravo ", "charlie")):
        await adapter._handle_inbound({
            "assistant_id": 7,
            "chat_id": 42,
            "message_id": 1000 + i,
            "user_id": "u",
            "text": piece,
            "files": [],
            "message_type": "standard",
        })
    await asyncio.sleep(0.15)
    assert adapter._state.last_user_text_by_chat[42] == "alpha bravo charlie"


# -----------------------------------------------------------------------------
# camelCase inbound payloads (0.5.3). The BGOS backend's WS inbound_message
# event uses camelCase keys (assistantId, chatId, messageId, messageType)
# while the REST `/api/v1/integrations/inbound` endpoint still returns
# snake_case. The adapter has to absorb both. Caught live on kc's server
# 2026-05-13 when every WS message was silently dropped at the
# `assistant_id is None` check and only the REST poll loop's 5-second
# fallback was delivering anything.
# -----------------------------------------------------------------------------


async def test_camelcase_inbound_dispatches():
    """A WS-shape camelCase payload must reach handle_message just like
    snake_case does. Concretely: assistantId / chatId / messageId /
    userId / messageType — exactly the keys the live backend emits."""
    adapter = _make_adapter()
    adapter._state.set_route(7, "default")
    received: list[Any] = []

    async def capture(event):
        received.append(event)

    adapter.handle_message = capture
    adapter._text_batch_window = 0.05  # speed up batching flush

    await adapter._handle_inbound({
        "assistantId": 7,
        "userId": "user_42",
        "chatId": 830,
        "messageId": 6041,
        "text": "test 1",
        "files": [],
        "messageType": "standard",
    })
    await asyncio.sleep(0.15)
    assert len(received) == 1
    assert received[0].text == f"[bgos message_id={received[0].message_id}]\ntest 1"


async def test_snake_case_takes_precedence_over_camel_alias():
    """If a payload contains BOTH (e.g. an over-eager translator upstream),
    the snake_case value wins. Guards against any future normalization
    in the backend that double-emits keys."""
    adapter = _make_adapter()
    adapter._state.set_route(7, "default")
    received: list[Any] = []

    async def capture(event):
        received.append(event)

    adapter.handle_message = capture
    adapter._text_batch_window = 0.05

    await adapter._handle_inbound({
        "assistant_id": 7,           # winner
        "assistantId": 999,          # ignored (would route to unknown assistant)
        "chat_id": 100,              # winner
        "chatId": 200,               # ignored
        "message_id": 5000,          # winner
        "messageId": 5001,           # ignored
        "user_id": "real_user",
        "userId": "wrong_user",
        "text": "ok",
        "files": [],
        "message_type": "standard",
        "messageType": "approval_request",  # ignored
    })
    await asyncio.sleep(0.15)
    assert len(received) == 1
    # If the camelCase had won, this would have routed to assistant 999
    # (unknown) and dropped → received would be empty.


async def test_camelcase_slash_command_routes_to_bridge_local(
    mock_bgos_server, monkeypatch,
):
    """Slash commands also have to honor the camelCase shape, since the
    same WS event channel delivers them. Use a bridge-local command
    (/status) so we can verify routing without needing an agent."""
    monkeypatch.setenv("BGOS_CHAT_STYLE", "everything")
    adapter = BGOSAdapter(BgosConfig(
        base_url=mock_bgos_server.url, pairing_token="pair_xyz",
    ))
    mock_bgos_server.on("POST", "/api/v1/messages").respond(200, {"id": 999})
    adapter._state.set_route(7, "default")

    try:
        await adapter._handle_inbound({
            "assistantId": 7,
            "userId": "u",
            "chatId": 42,
            "messageId": 100,
            "text": "/status",
            "files": [],
            "messageType": "slash_command",
            "commandName": "status",
            "commandArgs": "",
        })
        # Bridge-local /status posts an ack via POST /api/v1/messages
        posts = [r for r in mock_bgos_server.requests
                 if r.method == "POST" and r.path == "/api/v1/messages"]
        assert len(posts) == 1
        body = posts[0].json_body
        assert body["chatId"] == 42
        assert "BGOS adapter status" in body["text"]
    finally:
        # Close the httpx client so the test doesn't leak the socket
        # into the next test (which would trip pytest -W error on an
        # unraisable ResourceWarning).
        await adapter.disconnect()


async def test_bridge_local_slash_command_advances_cursor(mock_bgos_server, tmp_path, monkeypatch):
    """Regression for the 0.5.7 hotfix: bridge-local slash commands
    (/new, /status, /retry, /resume, /help) must advance the inbound
    cursor BEFORE the bridge-local short-circuit returns.

    Live-server symptom caught 2026-05-15: a single /new produced 50+
    "Conversation reset" acks. Root cause: cursor wasn't saved on the
    bridge-local branch, so the REST poll re-fetched the same /new from
    `inbound?since_message_id=<stale>` every 5s and re-dispatched it
    forever. The fix moves _save_last_id ahead of the slash-command
    routing block so every accepted event advances the cursor."""
    # _save_last_id persists to ~/.hermes/bgos_last_id by default; pin
    # it to an isolated tmpdir so the test (a) doesn't pollute the dev
    # machine's real cursor and (b) starts from a known clean baseline.
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))

    adapter = BGOSAdapter(BgosConfig(
        base_url=mock_bgos_server.url, pairing_token="pair_xyz",
    ))
    mock_bgos_server.on("POST", "/api/v1/messages").respond(200, {"id": 999})
    adapter._state.set_route(7, "default")

    try:
        # Cursor file doesn't exist yet → reads as 0.
        assert adapter._load_last_id() == 0

        await adapter._handle_inbound({
            "assistant_id": 7,
            "user_id": "u",
            "chat_id": 42,
            "message_id": 500,
            "text": "/new",
            "files": [],
            "message_type": "slash_command",
            "command_name": "new",
            "command_args": "",
        })

        # The cursor MUST advance, otherwise the REST poll's
        # since_message_id stays at 0 and re-fetches /new on every
        # 5s tick → infinite "Conversation reset" loop.
        assert adapter._load_last_id() == 500
    finally:
        await adapter.disconnect()


async def test_camelcase_files_inbound():
    """Inbound camelCase with attachments. files[] payload elements are
    NOT touched by _normalize_inbound_payload (file entries use their own
    field names like fileName/fileMimeType handled by _format_inbound_files
    separately); we only verify the top-level keys translate."""
    adapter = _make_adapter()
    adapter._state.set_route(7, "default")
    received: list[Any] = []

    async def capture(event):
        received.append(event)

    adapter.handle_message = capture

    await adapter._handle_inbound({
        "assistantId": 7,
        "userId": "u",
        "chatId": 42,
        "messageId": 100,
        "text": "look at this",
        "files": [{"filename": "a.png", "mime": "image/png",
                   "url": "https://s3.example/a.png"}],
        "messageType": "standard",
    })
    # File-bearing messages bypass batching → flush immediate, no sleep
    assert len(received) == 1


async def test_voice_note_url_routes_to_gateway_voice(
    mock_bgos_server,
    monkeypatch,
):
    payload = b"OggS\x00url-voice"
    mock_bgos_server.on("GET", "/voice.ogg").respond(200, data=payload)
    url = f"{mock_bgos_server.url}/voice.ogg"
    adapter = _make_gateway_adapter(monkeypatch)
    received = _capture_gateway_messages(adapter)

    await adapter._handle_inbound({
        "assistant_id": 7,
        "user_id": "u",
        "chat_id": 42,
        "message_id": 101,
        "text": "listen",
        "files": [{"filename": "voice.ogg", "mime": "audio/ogg", "url": url}],
        "message_type": "standard",
    })

    assert len(received) == 1
    event = received[0]
    assert event.message_type == GatewayMessageType.VOICE
    assert event.text.startswith("[bgos message_id=101]\nlisten\n")
    assert len(event.media_urls) == 1
    assert Path(event.media_urls[0]).read_bytes() == payload
    assert event.media_types == ["audio/ogg"]
    assert f"- [voice.ogg]({url}) (audio/ogg)" in event.text


async def test_voice_note_data_uri_routes_to_gateway_voice(monkeypatch):
    payload = b"OggS\x00data-uri-voice"
    data_uri = "data:audio/ogg;base64," + base64.b64encode(payload).decode("ascii")
    adapter = _make_gateway_adapter(monkeypatch)
    received = _capture_gateway_messages(adapter)

    await adapter._handle_inbound({
        "assistant_id": 7,
        "user_id": "u",
        "chat_id": 42,
        "message_id": 102,
        "text": "listen",
        "files": [{
            "filename": "voice.ogg",
            "mime": "audio/ogg",
            "dataUri": data_uri,
        }],
        "message_type": "standard",
    })

    assert len(received) == 1
    event = received[0]
    assert event.message_type == GatewayMessageType.VOICE
    assert len(event.media_urls) == 1
    assert Path(event.media_urls[0]).read_bytes() == payload
    assert event.media_types == ["audio/ogg"]
    assert f"- [voice.ogg]({data_uri}) (audio/ogg)" in event.text


async def test_voice_note_non_audio_file_stays_text(monkeypatch):
    url = "https://files.example/report.pdf"
    adapter = _make_gateway_adapter(monkeypatch)
    received = _capture_gateway_messages(adapter)

    await adapter._handle_inbound({
        "assistant_id": 7,
        "user_id": "u",
        "chat_id": 42,
        "message_id": 103,
        "text": "read this",
        "files": [{"filename": "report.pdf", "mime": "application/pdf", "url": url}],
        "message_type": "standard",
    })

    assert len(received) == 1
    event = received[0]
    assert event.message_type == GatewayMessageType.TEXT
    assert event.media_urls == []
    assert f"- [report.pdf]({url}) (application/pdf)" in event.text


async def test_voice_note_oversized_url_stays_text(
    mock_bgos_server,
    monkeypatch,
):
    mock_bgos_server.on("GET", "/huge.ogg").respond(
        200,
        data=b"",
        headers={"Content-Length": str(25 * 1024 * 1024 + 1)},
    )
    url = f"{mock_bgos_server.url}/huge.ogg"
    adapter = _make_gateway_adapter(monkeypatch)
    received = _capture_gateway_messages(adapter)

    await adapter._handle_inbound({
        "assistant_id": 7,
        "user_id": "u",
        "chat_id": 42,
        "message_id": 104,
        "text": "listen",
        "files": [{"filename": "huge.ogg", "mime": "audio/ogg", "url": url}],
        "message_type": "standard",
    })

    assert len(received) == 1
    event = received[0]
    assert event.message_type == GatewayMessageType.TEXT
    assert event.media_urls == []
    assert f"- [huge.ogg]({url}) (audio/ogg)" in event.text


async def test_voice_note_disabled_stays_text(monkeypatch):
    monkeypatch.setenv("BGOS_VOICE_NOTES", "off")
    data_uri = "data:audio/ogg;base64,T2dnUw=="
    adapter = _make_gateway_adapter(monkeypatch)
    received = _capture_gateway_messages(adapter)

    await adapter._handle_inbound({
        "assistant_id": 7,
        "user_id": "u",
        "chat_id": 42,
        "message_id": 105,
        "text": "listen",
        "files": [{
            "filename": "voice.ogg",
            "mime": "audio/ogg",
            "dataUri": data_uri,
        }],
        "message_type": "standard",
    })

    assert len(received) == 1
    event = received[0]
    assert event.message_type == GatewayMessageType.TEXT
    assert event.media_urls == []
    assert f"- [voice.ogg]({data_uri}) (audio/ogg)" in event.text


async def test_voice_note_slash_command_stays_command(monkeypatch):
    data_uri = "data:audio/ogg;base64,T2dnUw=="
    adapter = _make_gateway_adapter(monkeypatch)
    received = _capture_gateway_messages(adapter)

    await adapter._handle_inbound({
        "assistant_id": 7,
        "user_id": "u",
        "chat_id": 42,
        "message_id": 106,
        "text": "/voicecheck",
        "files": [{
            "filename": "voice.ogg",
            "mime": "audio/ogg",
            "dataUri": data_uri,
        }],
        "message_type": "slash_command",
        "command_name": "voicecheck",
        "command_args": "",
    })

    assert len(received) == 1
    event = received[0]
    assert event.message_type == GatewayMessageType.COMMAND
    assert event.media_urls == []
    assert f"- [voice.ogg]({data_uri}) (audio/ogg)" in event.text


async def test_voice_note_gateway_without_voice_type_stays_text(monkeypatch):
    class OldMessageType:
        TEXT = GatewayMessageType.TEXT
        COMMAND = GatewayMessageType.COMMAND
        VOICE = GatewayMessageType.VOICE

    monkeypatch.delattr(OldMessageType, "VOICE")
    data_uri = "data:audio/ogg;base64,T2dnUw=="
    adapter = _make_gateway_adapter(monkeypatch, OldMessageType)
    received = _capture_gateway_messages(adapter)

    await adapter._handle_inbound({
        "assistant_id": 7,
        "user_id": "u",
        "chat_id": 42,
        "message_id": 107,
        "text": "listen",
        "files": [{
            "filename": "voice.ogg",
            "mime": "audio/ogg",
            "dataUri": data_uri,
        }],
        "message_type": "standard",
    })

    assert len(received) == 1
    event = received[0]
    assert event.message_type == GatewayMessageType.TEXT
    assert event.media_urls == []
    assert f"- [voice.ogg]({data_uri}) (audio/ogg)" in event.text


async def test_voice_note_voice_constructor_failure_stays_text(monkeypatch):
    class RejectVoiceEvent(GatewayMessageEvent):
        def __init__(self, *args, **kwargs):
            if kwargs.get("message_type") == GatewayMessageType.VOICE:
                raise RuntimeError("VOICE is not supported")
            super().__init__(*args, **kwargs)

    data_uri = "data:audio/ogg;base64,T2dnUw=="
    adapter = _make_gateway_adapter(monkeypatch)
    monkeypatch.setattr(
        bgos_adapter_module, "_GatewayMessageEvent", RejectVoiceEvent,
    )
    received = _capture_gateway_messages(adapter)

    await adapter._handle_inbound({
        "assistant_id": 7,
        "user_id": "u",
        "chat_id": 42,
        "message_id": 108,
        "text": "listen",
        "files": [{
            "filename": "voice.ogg",
            "mime": "audio/ogg",
            "dataUri": data_uri,
        }],
        "message_type": "standard",
    })

    assert len(received) == 1
    event = received[0]
    assert event.message_type == GatewayMessageType.TEXT
    assert event.media_urls == []
    assert event.text.startswith("[bgos message_id=108]\nlisten\n")
    assert f"- [voice.ogg]({data_uri}) (audio/ogg)" in event.text


async def test_normalize_inbound_payload_is_zero_copy_for_snake_only():
    """Hot-path optimization: when no camelCase aliases are present, the
    helper returns the input dict object unchanged (no allocation)."""
    from hermes_channel_bgos.bgos_adapter import _normalize_inbound_payload
    original = {
        "assistant_id": 7, "chat_id": 1, "message_id": 1,
        "user_id": "u", "text": "x", "files": [],
        "message_type": "standard",
    }
    result = _normalize_inbound_payload(original)
    assert result is original  # same object, not a copy


async def test_normalize_inbound_payload_does_not_mutate_input():
    """When aliases ARE present, the helper returns a NEW dict so callers
    can rely on the input being untouched (e.g. for logging)."""
    from hermes_channel_bgos.bgos_adapter import _normalize_inbound_payload
    original = {"assistantId": 7, "chatId": 1, "messageId": 1}
    result = _normalize_inbound_payload(original)
    assert result is not original
    assert "assistant_id" not in original  # input unchanged
    assert result["assistant_id"] == 7


# -----------------------------------------------------------------------------
# Hot-refresh on unknown assistant_id (v0.8.0). When a message arrives for an
# assistant the adapter doesn't know — almost always because the user exposed a
# new agent in BGOS *after* the gateway started — the adapter re-fetches whoami,
# rebinds, and retries the lookup once instead of dropping until restart.
# -----------------------------------------------------------------------------


class _FakeWs:
    def __init__(self):
        self.bound: list[int] | None = None
        self.unbound: list[int] = []

    def bind_assistants(self, ids):
        self.bound = list(ids)

    def unbind_assistant(self, aid):
        self.unbound.append(aid)


async def test_hot_refresh_recovers_unknown_assistant(monkeypatch):
    adapter = _make_adapter()
    adapter._state.set_route(7, "hades")
    fake_ws = _FakeWs()
    adapter._ws = fake_ws
    adapter._text_batch_window = 0.05

    async def fake_whoami():
        return {
            "pairing_id": 1, "user_id": "owner",
            "assistants": [
                {"assistant_id": 7, "agent_route": "hades"},
                {"assistant_id": 892, "agent_route": "default"},
            ],
        }
    monkeypatch.setattr(adapter._api, "whoami", fake_whoami)

    handled: list[Any] = []

    async def capture(event):
        handled.append(event)
    adapter.handle_message = capture

    await adapter._handle_inbound({
        "assistant_id": 892, "chat_id": 5, "message_id": 1000,
        "user_id": "owner", "text": "hello", "files": [],
        "message_type": "standard",
    })
    await asyncio.sleep(0.15)

    assert adapter._state.get_route(892) == "default"
    assert fake_ws.bound is not None and 892 in fake_ws.bound
    assert len(handled) == 1
    assert handled[0].text == "[bgos message_id=1000]\nhello"
    await adapter._api.close()


async def test_hot_refresh_still_unknown_is_dropped(monkeypatch):
    adapter = _make_adapter()
    adapter._state.set_route(7, "hades")
    adapter._ws = _FakeWs()

    calls: list[int] = []

    async def fake_whoami():
        calls.append(1)
        return {"pairing_id": 1, "assistants": [{"assistant_id": 7, "agent_route": "hades"}]}
    monkeypatch.setattr(adapter._api, "whoami", fake_whoami)

    handled: list[Any] = []

    async def capture(event):
        handled.append(event)
    adapter.handle_message = capture

    await adapter._handle_inbound({
        "assistant_id": 999, "chat_id": 5, "message_id": 1,
        "user_id": "u", "text": "x", "files": [],
        "message_type": "standard",
    })
    assert handled == []
    assert len(calls) == 1  # refresh attempted exactly once
    await adapter._api.close()


async def test_hot_refresh_cooldown_limits_whoami(monkeypatch):
    adapter = _make_adapter()
    adapter._state.set_route(7, "hades")
    adapter._ws = _FakeWs()
    adapter._scope_refresh_cooldown = 60.0  # long → 2nd refresh gated

    calls: list[int] = []

    async def fake_whoami():
        calls.append(1)
        return {"pairing_id": 1, "assistants": [{"assistant_id": 7, "agent_route": "hades"}]}
    monkeypatch.setattr(adapter._api, "whoami", fake_whoami)

    async def noop(event):
        pass
    adapter.handle_message = noop

    for mid in (1, 2):
        await adapter._handle_inbound({
            "assistant_id": 999, "chat_id": 5, "message_id": mid,
            "user_id": "u", "text": "x", "files": [],
            "message_type": "standard",
        })
    assert len(calls) == 1  # second inbound's refresh blocked by cooldown
    await adapter._api.close()


# ---------------------------------------------------------------------------
# Server-authoritative chat addressing (2026-05-30 hardening). The adapter
# must never originate a chat id the agent invented: outbound send/edit/
# get_chat_info are restricted to chats actually received inbound, and the
# opaque sessionHandle carried on inbound is round-tripped back instead of a
# raw chatId. See bgos_adapter.UnknownChatTarget / _resolve_outbound_target.
# ---------------------------------------------------------------------------


async def test_inbound_records_chat_and_session_handle():
    """An inbound event marks its chat as received and stashes the
    server-minted sessionHandle keyed by chat."""
    adapter = _make_adapter()
    adapter._state.set_route(7, "default")

    async def noop(event):
        pass
    adapter.handle_message = noop

    await adapter._handle_inbound({
        "assistant_id": 7,
        "chat_id": 42,
        "message_id": 1,
        "user_id": "u",
        "text": "hello",
        "files": [],
        "message_type": "standard",
        "sessionHandle": "sh_opaque_abc",
    })
    assert adapter._state.has_received_chat(42)
    assert adapter._state.session_handle_for_chat(42) == "sh_opaque_abc"


async def test_inbound_records_chat_without_handle():
    """Older backends that don't mint a sessionHandle still get the chat
    recorded (so replies aren't blocked); handle resolution returns None."""
    adapter = _make_adapter()
    adapter._state.set_route(7, "default")

    async def noop(event):
        pass
    adapter.handle_message = noop

    await adapter._handle_inbound({
        "assistant_id": 7, "chat_id": 77, "message_id": 1,
        "user_id": "u", "text": "hi", "files": [], "message_type": "standard",
    })
    assert adapter._state.has_received_chat(77)
    assert adapter._state.session_handle_for_chat(77) is None


async def test_inbound_accepts_snake_case_session_handle():
    """REST backfill uses snake_case `session_handle`; capture it too."""
    adapter = _make_adapter()
    adapter._state.set_route(7, "default")

    async def noop(event):
        pass
    adapter.handle_message = noop

    await adapter._handle_inbound({
        "assistant_id": 7, "chat_id": 88, "message_id": 1,
        "user_id": "u", "text": "hi", "files": [], "message_type": "standard",
        "session_handle": "sh_rest_xyz",
    })
    assert adapter._state.session_handle_for_chat(88) == "sh_rest_xyz"


async def test_send_rejects_unreceived_chat_without_dispatch(monkeypatch):
    """send() to a chat the adapter never received inbound is rejected and
    no POST is attempted (the adapter never originates an invented id)."""
    adapter = _make_adapter()
    posted: list[Any] = []

    async def boom_send(**kwargs):
        posted.append(kwargs)
        raise AssertionError("must not POST for an unreceived chat")

    monkeypatch.setattr(adapter._api, "post_send_message", boom_send)
    monkeypatch.setattr(adapter._api, "post_message", boom_send)

    result = await adapter.send(chat_id=99999, content="who am I talking to?")
    assert result.success is False
    assert result.error == "unknown_chat_target"
    assert posted == []


async def test_send_round_trips_session_handle(monkeypatch):
    """When the inbound for a chat carried a sessionHandle, send() forwards
    it in the outbound POST body (so the server resolves the chat from the
    opaque handle, not the raw id)."""
    adapter = _make_adapter()
    adapter._state.record_inbound_chat(42, "sh_handle_42")
    captured: dict = {}

    async def fake_post_message(**kwargs):
        captured.update(kwargs)
        return {"id": 555}

    # No chat-owner resolution → falls to post_message path.
    async def no_owner(chat_id):
        return None

    monkeypatch.setattr(adapter._api, "post_message", fake_post_message)
    monkeypatch.setattr(adapter, "_assistant_id_for_chat", no_owner)

    result = await adapter.send(chat_id=42, content="reply text")
    assert result.success is True
    assert captured["session_handle"] == "sh_handle_42"
    assert captured["chat_id"] == 42


async def test_send_received_chat_without_handle_passes_none(monkeypatch):
    """A received chat with no stashed handle still sends (raw chatId during
    the rollout window); session_handle is None."""
    adapter = _make_adapter()
    adapter._state.record_inbound_chat(42)
    captured: dict = {}

    async def fake_post_message(**kwargs):
        captured.update(kwargs)
        return {"id": 556}

    async def no_owner(chat_id):
        return None

    monkeypatch.setattr(adapter._api, "post_message", fake_post_message)
    monkeypatch.setattr(adapter, "_assistant_id_for_chat", no_owner)

    result = await adapter.send(chat_id=42, content="reply text")
    assert result.success is True
    assert captured["session_handle"] is None


async def test_edit_message_rejects_unreceived_chat(monkeypatch):
    """edit_message() into a chat the adapter never received is rejected and
    never PATCHes."""
    adapter = _make_adapter()

    async def boom_patch(*args, **kwargs):
        raise AssertionError("must not PATCH for an unreceived chat")

    monkeypatch.setattr(adapter._api, "patch_message", boom_patch)

    result = await adapter.edit_message(
        chat_id=99999, message_id=300, content="updated",
    )
    assert result.success is False
    assert result.error == "unknown_chat_target"


async def test_get_chat_info_rejects_unreceived_chat():
    """get_chat_info() raises for a chat the adapter never received."""
    from hermes_channel_bgos.bgos_adapter import UnknownChatTarget

    adapter = _make_adapter()
    with pytest.raises(UnknownChatTarget):
        await adapter.get_chat_info(99999)


async def test_get_chat_info_accepts_received_chat():
    adapter = _make_adapter()
    adapter._state.record_inbound_chat(42)
    info = await adapter.get_chat_info(42)
    assert info == {"platform": "bgos", "chat_id": 42}
