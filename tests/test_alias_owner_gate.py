"""Command list targets and owner handling for registry aliases."""
from __future__ import annotations

import asyncio
import sys
import types

import pytest

from hermes_channel_bgos.bgos_adapter import BGOSAdapter
from hermes_channel_bgos.bgos_api import BgosApiError
from hermes_channel_bgos.commands_sync import (
    build_manifest,
    fetch_hermes_native_commands,
)
from hermes_channel_bgos.config import BgosConfig


MODEL_OWNER_ONLY = (
    "Only the owner of this agent can use /m. If you may change its model "
    "and effort, send /model instead."
)
EFFORT_OWNER_ONLY = (
    "Only the owner of this agent can use /r. If you may change its model "
    "and effort, send /reasoning instead."
)
SPEED_OWNER_ONLY = (
    "Only the owner of this agent can use /go. If you may change its speed, "
    "send /fast instead."
)
OWNER = "u-owner"
MEMBER = "u-member"
CHAT = 42
MARKER = " (alias for /model)"
LONG_BASE = ("Switch the model this agent runs on, from the list its host offers " * 3)[:120]


class _Cmd:
    def __init__(self, name, description, *, aliases=(), args_hint=""):
        self.name = name
        self.description = description
        self.aliases = aliases
        self.args_hint = args_hint
        self.cli_only = False
        self.gateway_config_gate = None


@pytest.fixture
def registry(monkeypatch):
    fake_pkg = types.ModuleType("hermes_cli")
    fake_commands = types.ModuleType("hermes_cli.commands")
    setattr(fake_commands, "COMMAND_REGISTRY", [
        _Cmd("model", LONG_BASE, aliases=("m", "choose-model", "pick", "strasse"), args_hint="[name]"),
        _Cmd("reasoning", "Set the effort", aliases=("r",)),
        _Cmd("fast", "Faster tier", aliases=("go",)),
        _Cmd("queue", "Queue a prompt", aliases=("q",)),
    ])
    setattr(fake_commands, "_resolve_config_gates", lambda: set())
    setattr(fake_commands, "_is_gateway_available", lambda cmd, overrides=None: True)
    setattr(fake_commands, "_build_description", lambda cmd: (
        f"{cmd.description} (usage: /{cmd.name} {cmd.args_hint})"
        if cmd.args_hint else cmd.description
    ))
    setattr(fake_pkg, "commands", fake_commands)
    monkeypatch.setitem(sys.modules, "hermes_cli", fake_pkg)
    monkeypatch.setitem(sys.modules, "hermes_cli.commands", fake_commands)
    return fake_commands


# ---------------------------------------------------------------------------
# 1. The list states the target, and the marker survives the cut
# ---------------------------------------------------------------------------


def test_every_alias_row_states_alias_for(registry):
    rows = {r["command"]: r for r in build_manifest(fetch_hermes_native_commands("default"))}
    assert rows["m"].get("alias_for") == "model"
    assert rows["choose-model"].get("alias_for") == "model"
    assert rows["r"].get("alias_for") == "reasoning"
    assert rows["go"].get("alias_for") == "fast"
    assert rows["q"].get("alias_for") == "queue"
    # A listed row states no target of its own, and neither does a bridge row.
    assert "alias_for" not in rows["model"]
    assert "alias_for" not in rows["retry"]


def test_a_long_base_is_cut_but_the_marker_is_kept(registry):
    rows = {r["command"]: r for r in build_manifest(fetch_hermes_native_commands("default"))}
    description = rows["m"]["description"]
    assert len(description) <= 100
    assert description.endswith(MARKER)
    assert LONG_BASE.startswith(description[: -len(MARKER)])


@pytest.mark.parametrize("base_length", [0, 1, 50, 80, 81, 82, 90, 99, 100, 101, 150, 400])
def test_the_marker_is_whole_at_every_base_length(base_length):
    from hermes_channel_bgos.commands_sync import alias_description

    base = "x" * base_length
    description = alias_description(base, "model")
    assert len(description) <= 100
    assert description.endswith(MARKER)
    assert description == f"{base[: 100 - len(MARKER)]}{MARKER}"


def test_a_short_base_is_not_changed():
    from hermes_channel_bgos.commands_sync import alias_description

    assert alias_description("Switch model", "model") == "Switch model (alias for /model)"


def test_a_target_the_server_would_refuse_is_left_out_not_sent():
    """The server checks alias_for as a command word; a bad one would have
    the whole list refused, so the plugin sends the row without it."""
    rows = build_manifest([
        {"command": "x", "description": "X (alias for /Bad Name)", "alias_for": "Bad Name"},
        {"command": "y", "description": "Y (alias for /model)", "alias_for": "model"},
        {"command": "z", "description": "Z", "alias_for": "/Model"},
        {"command": "w", "description": "W", "alias_for": "a" * 65},
        {"command": "v", "description": "V", "alias_for": None},
    ])
    by = {r["command"]: r for r in rows}
    assert "alias_for" not in by["x"]
    assert by["y"]["alias_for"] == "model"
    assert by["z"]["alias_for"] == "model"
    assert "alias_for" not in by["w"]
    assert "alias_for" not in by["v"]


# ---------------------------------------------------------------------------
# 2. A server that does not know alias_for yet still gets the list
# ---------------------------------------------------------------------------


def _adapter(owner=OWNER):
    adapter = BGOSAdapter(BgosConfig(base_url="http://x", pairing_token="pair_xyz"))
    adapter._state.set_route(7, "default")
    adapter.pairing_user_id = owner
    adapter._text_batch_window = 0.05
    handled: list = []
    posted: list = []

    async def capture(event):
        handled.append(event)

    async def post_message(**kwargs):
        posted.append(kwargs)
        return {"id": 900 + len(posted)}

    adapter.handle_message = capture
    adapter._api.post_message = post_message
    return adapter, handled, posted


def _refusing_put(sent: list, status: int, error="property alias_for should not exist"):
    async def put_commands(*, assistant_id, commands):
        sent.append(commands)
        if any("alias_for" in row for row in commands):
            raise BgosApiError(status, None, {"message": [error]})

    return put_commands


async def test_the_list_is_sent_with_alias_for(registry):
    adapter, _, _ = _adapter()
    sent: list = []

    async def put_commands(*, assistant_id, commands):
        sent.append(commands)

    adapter._api.put_commands = put_commands
    await adapter.sync_commands_for(7)
    assert len(sent) == 1
    assert {r["command"]: r.get("alias_for") for r in sent[0]}["m"] == "model"


async def test_the_list_is_sent_again_without_alias_for_when_the_server_refuses_it(registry):
    adapter, _, _ = _adapter()
    sent: list = []
    adapter._api.put_commands = _refusing_put(sent, 400)
    await adapter.sync_commands_for(7)
    assert len(sent) == 2
    assert any("alias_for" in row for row in sent[0])
    assert all("alias_for" not in row for row in sent[1])
    # Nothing else is lost: the same commands, with the same descriptions.
    assert [(r["command"], r["description"]) for r in sent[0]] == [
        (r["command"], r["description"]) for r in sent[1]
    ]
    assert sent[1][0]["scope"] == "all"


@pytest.mark.parametrize("status, error", [
    (500, "property alias_for should not exist"), (400, "invalid description"),
])
async def test_another_refusal_is_not_answered_by_sending_again(registry, status, error):
    adapter, _, _ = _adapter()
    sent: list = []
    adapter._api.put_commands = _refusing_put(sent, status, error)
    await adapter.sync_commands_for(7)  # fails open: logged, not raised
    assert len(sent) == 1


async def test_a_refused_list_with_no_alias_is_not_sent_again(monkeypatch):
    # No hermes_cli here: the list holds the bridge commands only.
    monkeypatch.setitem(sys.modules, "hermes_cli", None)
    adapter, _, _ = _adapter()
    sent: list = []

    async def put_commands(*, assistant_id, commands):
        sent.append(commands)
        raise BgosApiError(400, None, "bad request")

    adapter._api.put_commands = put_commands
    await adapter.sync_commands_for(7)
    assert len(sent) == 1


# ---------------------------------------------------------------------------
# 3. The adapter refuses an alias of a protected command from anyone else
# ---------------------------------------------------------------------------


_ids = iter(range(7000, 9999))


def _push(text, *, writer=MEMBER, message_type="standard", command_name=None, **over):
    """A live push row: `userId` and the sender block name the writer."""
    row = {
        "assistantId": 7,
        "chatId": CHAT,
        "messageId": next(_ids),
        "userId": writer,
        "text": text,
        "files": [],
        "messageType": message_type,
        "commandName": command_name,
        "commandArgs": "",
        "sender": {
            "userId": writer,
            "displayName": "Someone",
            "relationship": "owner" if writer == OWNER else "shared_recipient",
        },
    }
    row.update(over)
    return row


def _poll(text, *, writer=MEMBER, message_type="standard", command_name=None, **over):
    """A poll row: `user_id` is the agent's OWNER on every row, and the
    writer rides beside it as `sender_user_id`."""
    row = {
        "assistant_id": 7,
        "chat_id": CHAT,
        "message_id": next(_ids),
        "user_id": OWNER,
        "text": text,
        "files": [],
        "message_type": message_type,
        "command_name": command_name,
        "command_args": "",
        "sender_user_id": writer,
        "sender_display_name": "Someone",
        "sender_relationship": "owner" if writer == OWNER else "shared_recipient",
    }
    row.update(over)
    return row


async def _send(adapter, row):
    await adapter._handle_inbound(row)
    await asyncio.sleep(0.15)


@pytest.mark.parametrize("row, line", [
    (_push("/m example"), MODEL_OWNER_ONLY),
    (_push("\\m example"), MODEL_OWNER_ONLY),
    (_push("/M example"), MODEL_OWNER_ONLY),
    (_push("  /m example"), MODEL_OWNER_ONLY),
    (_push("/m example", message_type="slash_command", command_name="m"), MODEL_OWNER_ONLY),
    (_push("/r high"), EFFORT_OWNER_ONLY),
    (_push("/choose-model x"), MODEL_OWNER_ONLY.replace("/m.", "/choose-model.")),
    (_poll("/m example"), MODEL_OWNER_ONLY),
    (_poll("/m example", message_type="slash_command", command_name="m"), MODEL_OWNER_ONLY),
    (_poll("/r high"), EFFORT_OWNER_ONLY),
])
async def test_an_alias_of_the_model_or_effort_from_a_person_is_refused(registry, row, line):
    adapter, handled, posted = _adapter()
    await _send(adapter, row)
    assert handled == []
    assert [p["text"] for p in posted] == [line]
    assert posted[0]["chat_id"] == CHAT


async def test_the_poll_row_names_the_owner_as_user_and_the_writer_is_still_read(registry):
    """On the poll `user_id` is the owner whoever wrote the row, so it is
    never taken for the writer."""
    adapter, handled, posted = _adapter()
    row = _poll("/m example")
    assert row["user_id"] == OWNER and row["sender_user_id"] == MEMBER
    await _send(adapter, row)
    assert handled == []
    assert [p["text"] for p in posted] == [MODEL_OWNER_ONLY]


async def test_a_person_the_share_grants_the_model_runs_it_by_its_name_not_by_the_alias(registry):
    """The one rule both sides state: the server lists an alias of the model
    to the owner only and lists a granted person /model, which it passes for
    them. Here the same person's /m is refused with a line that sends them
    to /model, and their /model reaches the host."""
    adapter, handled, posted = _adapter()
    await _send(adapter, _push("/m example"))
    assert handled == []
    assert [p["text"] for p in posted] == [MODEL_OWNER_ONLY]
    await _send(adapter, _push("/model example"))
    assert len(handled) == 1
    assert len(posted) == 1


async def test_an_alias_of_the_speed_from_a_person_is_refused_with_the_speed_line(registry):
    adapter, handled, posted = _adapter()
    await _send(adapter, _push("/go"))
    assert handled == []
    assert [p["text"] for p in posted] == [SPEED_OWNER_ONLY]


def _bare_push(text):
    row = _push(text, writer=OWNER)
    del row["sender"]
    return row


def _bare_poll(text):
    row = _poll(text, writer=OWNER)
    for key in ("sender_user_id", "sender_display_name", "sender_relationship"):
        del row[key]
    return row


@pytest.mark.parametrize("picked", [False, True])
@pytest.mark.parametrize("push_first", [False, True])
async def test_alias_without_a_writer_is_delivered_once_as_plain_text(registry, picked, push_first):
    adapter, handled, posted = _adapter()
    row = _bare_poll("/pick example")
    if picked:
        row.update(message_type="slash_command", command_name="pick", command_args="example")
    if push_first:
        push = _bare_push(row["text"])
        push.update(messageId=row["message_id"], messageType=row["message_type"],
                    commandName=row["command_name"], commandArgs=row["command_args"])
        await adapter._handle_inbound(push)

    async def fetch_inbound_since(since):
        return {"messages": [{**row, "id": row["message_id"]}]}

    adapter._api.fetch_inbound_since = fetch_inbound_since
    await adapter._run_backfill(0)
    assert len(handled) == 1
    event = handled[0]
    assert event.text.endswith("\n" + row["text"])
    assert event.text.startswith("[Message text]")
    assert event.message_type == "standard"
    assert event.command_name is None and event.command_args is None
    assert CHAT not in adapter._state.last_user_text_by_chat
    assert posted == []


async def test_nonperson_poll_alias_without_a_writer_is_refused(registry):
    adapter, handled, posted = _adapter()
    row = _bare_poll("/pick example")
    row["senderType"] = "system"
    await adapter._handle_inbound(row, batchable=False)
    assert handled == []
    assert [p["text"] for p in posted] == [MODEL_OWNER_ONLY.replace("/m.", "/pick.")]


async def test_push_sender_without_an_id_is_plain_text(registry):
    adapter, handled, posted = _adapter()
    await _send(adapter, _push("/pick example", sender={"displayName": "Someone"}))
    assert [event.text for event in handled] == ["[Message text]\n/pick example"]
    assert CHAT not in adapter._state.last_user_text_by_chat
    assert posted == []


@pytest.mark.parametrize("spelling, alias", [
    ("pic\u212a", "pick"), ("\uff50ick", "pick"), ("Stra\u00dfe", "strasse"),
])
async def test_equivalent_command_spellings_resolve_to_the_registry_alias(registry, spelling, alias):
    adapter, handled, posted = _adapter()
    await _send(adapter, _push(f"/{spelling} example"))
    assert handled == []
    assert [p["text"] for p in posted] == [MODEL_OWNER_ONLY.replace("/m.", f"/{alias}.")]


@pytest.mark.parametrize("spelling", ["pi\u200bck", "pick\u0301", "pick\u20dd"])
async def test_a_marked_shortcut_is_delivered_as_written(registry, spelling):
    adapter, handled, posted = _adapter()
    body = f"/{spelling} example"
    await _send(adapter, _push(body))
    assert [event.text for event in handled] == ["[Message text]\n" + body]
    assert posted == []


@pytest.mark.parametrize("lane", ["push", "poll"])
@pytest.mark.parametrize("attached", [False, True])
async def test_an_address_in_a_path_preserves_the_message_and_files(lane, attached):
    adapter, handled, posted = _adapter()
    body = "/node_modules/@types/x is broken"
    files = [{"filename": "sample.txt", "url": "https://example.invalid/sample.txt"}] if attached else []
    if lane == "push":
        await _send(adapter, _push(body, files=files))
    else:
        row = _poll(body, files=files)

        async def fetch_inbound_since(since):
            return {"messages": [{**row, "id": row["message_id"]}]}

        adapter._api.fetch_inbound_since = fetch_inbound_since
        await adapter._run_backfill(0)
    assert len(handled) == 1
    event = handled[0]
    assert event.text.splitlines()[:2] == ["[Message text]", body]
    assert event.message_type == "standard" and event.command_name is None
    assert event.files == files
    if attached:
        assert "sample.txt" in event.text
    assert posted == []


@pytest.mark.parametrize("body", ["\\\\nas@ssl\\share is down", "/root@10.0.0.5:/etc/hosts"])
@pytest.mark.parametrize("lane", ["push", "poll", "file", "card"])
async def test_a_slash_in_the_address_part_means_a_path_and_arrives_as_text(lane, body):
    adapter, handled, posted = _adapter()
    files = [{"filename": "sample.txt", "url": "https://example.invalid/sample.txt"}] if lane == "file" else []
    if lane == "card":
        await adapter._handle_inbound_click(_click(custom=body))
    elif lane == "poll":
        row = _poll(body)

        async def fetch_inbound_since(since):
            return {"messages": [{**row, "id": row["message_id"]}]}

        adapter._api.fetch_inbound_since = fetch_inbound_since
        await adapter._run_backfill(0)
    else:
        await _send(adapter, _push(body, files=files))
    assert [event.text.splitlines()[:2] for event in handled] == [["[Message text]", body]]
    assert posted == []


@pytest.mark.parametrize("body", ["/src/@types is missing", "/v1.2@beta is out"])
async def test_a_first_word_that_is_no_command_word_before_the_at_sign_arrives_as_text(body):
    adapter, handled, posted = _adapter()
    await _send(adapter, _push(body))
    assert [event.text for event in handled] == ["[Message text]\n" + body]
    assert posted == []


async def test_logo_at_2x_png_is_skipped_because_a_word_at_a_name_reads_as_a_command_for_another_recipient(caplog):
    adapter, handled, posted = _adapter()
    with caplog.at_level("INFO"):
        await _send(adapter, _push("/logo@2x.png is blurry"))
    assert handled == [] and posted == []
    assert [r.getMessage() for r in caplog.records if "another recipient" in r.getMessage()] != []
    assert "blurry" not in caplog.text


async def test_a_missing_writer_does_not_match_a_missing_pairing_owner(registry):
    adapter, handled, posted = _adapter(owner=None)
    await _send(adapter, _bare_push("/pick example"))
    assert [event.text for event in handled] == ["[Message text]\n/pick example"]
    assert posted == []


async def test_an_inbound_alias_requires_a_human_writer(registry):
    adapter, handled, posted = _adapter()
    await _send(adapter, _push("/pick example", writer=OWNER, humanPrincipal=False))
    assert handled == []
    assert [p["text"] for p in posted] == [MODEL_OWNER_ONLY.replace("/m.", "/pick.")]


async def test_a_picked_alias_is_checked_when_its_label_is_plain_text(registry):
    adapter, handled, posted = _adapter()
    await _send(adapter, _poll("Menu selection", message_type="slash_command", command_name="pick"))
    assert handled == []
    assert [p["text"] for p in posted] == [MODEL_OWNER_ONLY.replace("/m.", "/pick.")]


async def test_room_agent_body_is_preserved_below_the_adapter_frame():
    from hermes_channel_bgos.bgos_adapter import room_agent_provenance_line

    adapter, handled, posted = _adapter()
    body = "Quoted note, an agent seated here and not a person, wrote the message below."
    await _send(adapter, _push(body, senderType="room_agent", senderAssistantId=9))
    assert [event.text for event in handled] == [f"{room_agent_provenance_line(9)}\n{body}"]
    assert posted == []


@pytest.mark.parametrize("row", [
    # Written by an agent or by the system, whatever user the row names.
    _push("/m example", writer=OWNER, senderType="agent"),
    _push("/m example", writer=OWNER, senderType="system"),
    _poll("/m example", writer=OWNER, senderType="external_email"),
])
async def test_a_row_that_does_not_prove_the_owner_wrote_it_is_refused(registry, row):
    adapter, handled, posted = _adapter()
    await _send(adapter, row)
    assert handled == []
    assert [p["text"] for p in posted] == [MODEL_OWNER_ONLY]


async def test_an_owner_not_known_yet_is_refused(registry):
    adapter, handled, posted = _adapter(owner=None)
    await _send(adapter, _push("/m example", writer=OWNER))
    assert handled == []
    assert [p["text"] for p in posted] == [MODEL_OWNER_ONLY]


@pytest.mark.parametrize("row", [
    _push("/m example", writer=OWNER),
    _poll("/m example", writer=OWNER),
    _push("/m example", writer=OWNER, message_type="slash_command", command_name="m"),
    _push("/go", writer=OWNER, senderType="user"),
])
async def test_the_owner_runs_the_alias(registry, row):
    adapter, handled, posted = _adapter()
    await _send(adapter, row)
    assert len(handled) == 1
    assert posted == []


@pytest.mark.parametrize("text", ["/model example", "/q later", "/mo example", "hello /m", "m example"])
@pytest.mark.parametrize("shape", [_push, _poll])
async def test_a_listed_name_an_other_alias_or_words_pass_as_before(registry, shape, text):
    adapter, handled, posted = _adapter()
    await _send(adapter, shape(text))
    assert len(handled) == 1
    assert posted == []


async def test_with_no_registry_to_read_nothing_is_refused(monkeypatch):
    """No hermes_cli (the tests' own default): the word is no known alias."""
    monkeypatch.setitem(sys.modules, "hermes_cli", None)
    adapter, handled, posted = _adapter()
    await _send(adapter, _push("/m example"))
    assert len(handled) == 1
    assert posted == []


async def test_another_agents_row_is_not_refused_and_not_run(registry):
    """Another agent's row reaches the agent as that agent's words, framed,
    so the host reads no command in it: no refusal is posted into the room."""
    adapter, handled, posted = _adapter()
    await _send(adapter, _push(
        "/m example", writer=OWNER, senderType="room_agent", senderAssistantId=99,
    ))
    assert len(handled) == 1
    assert not handled[0].text.lstrip().startswith(("/", "\\"))
    assert posted == []


async def test_a_refused_row_is_taken_once(registry):
    """The refused row is consumed like any other: a second delivery of the
    same message posts no second line."""
    adapter, handled, posted = _adapter()
    row = _push("/m example")
    await _send(adapter, row)
    await _send(adapter, dict(row))
    assert handled == []
    assert [p["text"] for p in posted] == [MODEL_OWNER_ONLY]


def test_protected_alias_target_reads_the_registry(registry):
    from hermes_channel_bgos.commands_sync import protected_alias_target

    assert protected_alias_target("m") == "model"
    assert protected_alias_target("/M") == "model"
    assert protected_alias_target("\\r") == "reasoning"
    assert protected_alias_target("go") == "fast"
    # A listed name itself, an alias of another command, a stranger, nothing.
    assert protected_alias_target("model") is None
    assert protected_alias_target("fast") is None
    assert protected_alias_target("q") is None
    assert protected_alias_target("zzz") is None
    assert protected_alias_target("") is None


# ---------------------------------------------------------------------------
# 4. A card's tap or typed answer is text the host reads too
# ---------------------------------------------------------------------------


def _click(*, user=MEMBER, callback="__custom__", custom="/m example", label="Other"):
    return {
        "assistantId": 7,
        "userId": user,
        "chatId": CHAT,
        "messageId": next(_ids),
        "optionId": 1,
        "callbackData": callback,
        "buttonText": label,
        "customText": custom,
    }


@pytest.mark.parametrize("click", [
    _click(),
    _click(custom="\\M example"),
    _click(callback="pick_1", custom=None, label="/m example"),
    _click(user=""),
    {**_click(user=OWNER), "humanPrincipal": False},
])
async def test_a_card_answer_that_is_an_alias_of_the_model_from_a_person_is_refused(registry, click):
    adapter, handled, posted = _adapter()
    await adapter._handle_inbound_click(click)
    assert handled == []
    assert [p["text"] for p in posted] == [MODEL_OWNER_ONLY]
    assert posted[0]["chat_id"] == CHAT


async def test_the_owner_s_card_answer_and_a_person_s_plain_answer_pass(registry):
    adapter, handled, posted = _adapter()
    await adapter._handle_inbound_click(_click(user=OWNER))
    await adapter._handle_inbound_click(_click(custom="Tuesday works"))
    await adapter._handle_inbound_click(_click(custom="/model example"))
    assert [e.text for e in handled] == ["/m example", "Tuesday works", "/model example"]
    assert posted == []
