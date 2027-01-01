"""A message sent while a gateway update question waits is kept (0.32.7).

Only the pairing owner answers the question. Everything else said in that
session meanwhile is held, and handed to the agent once, as plain words, when
the question is gone, in the order it was held. From then on new messages go in
at once, also while held ones still wait. The owner's commands are never held.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
from types import SimpleNamespace

import pytest

import hermes_channel_bgos.bgos_adapter as mod
import hermes_channel_bgos.cursors as cursors_mod
from hermes_channel_bgos.bgos_adapter import BGOSAdapter
from hermes_channel_bgos.config import BgosConfig
from tests.mocks.mock_hermes import MessageEvent, MessageType

AGENT, OTHER_AGENT, CHAT, OTHER_CHAT = 7, 8, 70, 71


class Runner:
    """The gateway's own rule: while a question is open for a session, the next
    text that reaches it is the answer, or a command it knows, which cancels
    the question and runs (gateway/run.py, _handle_message)."""

    def __init__(self, per_agent: bool = False) -> None:
        self._update_prompt_pending: dict[str, bool] = {}
        self.per_agent = per_agent
        self.answers: list[str] = []
        self.taken: list = []

    def _session_key_for_source(self, source) -> str:
        return f"{source.chat_id}:{source.profile}" if self.per_agent else source.chat_id

    async def handle(self, event) -> None:
        key = self._session_key_for_source(event.source)
        text = event.text
        name = text.split()[0][1:] if text.startswith("/") else None
        if self._update_prompt_pending.pop(key, None) and name not in ("stop", "memory"):
            self.answers.append({"approve": "y", "deny": "n"}.get(name, text))
        else:
            self.taken.append(event)

    @property
    def texts(self) -> list[str]:
        return [e.text.split("\n", 1)[-1] for e in self.taken]


class Server:
    """The poll: every user row past the id it is asked from."""

    def __init__(self) -> None:
        self.rows: list[dict] = []
        self.posted: list[dict] = []

    async def fetch_inbound_since(self, since: int) -> dict:
        return {"messages": [dict(r) for r in self.rows if r["id"] > since]}

    async def close(self) -> None:
        pass

    async def post_message(self, **kwargs) -> dict:
        self.posted.append(kwargs)
        return {"id": 9000 + len(self.posted)}


@pytest.fixture
def world(monkeypatch):
    """start() is a gateway start; a second one is a restart on the same home."""
    monkeypatch.setattr(mod, "_GatewayMessageEvent", MessageEvent)
    monkeypatch.setattr(mod, "_GatewayMessageType", MessageType)
    monkeypatch.setattr(mod, "_HELD_TAG_POLL_S", 0.001)
    base = mod.BasePlatformAdapter
    monkeypatch.setattr(
        base, "set_message_handler",
        lambda self, handler: setattr(self, "_message_handler", handler), raising=False,
    )

    async def take(self, event):
        await self._message_handler(event)

    monkeypatch.setattr(base, "handle_message", take)
    monkeypatch.setattr(
        BGOSAdapter, "_stamp_source_profile",
        lambda self, source, route: setattr(source, "profile", route),
    )
    server = Server()

    def start(per_agent: bool = False):
        adapter = BGOSAdapter(BgosConfig(base_url="http://x", pairing_token="pair_xyz"))
        adapter._api = server
        adapter.pairing_user_id = "owner"
        adapter._text_batch_window = 0.01
        adapter.build_source = lambda *, chat_id, user_id: SimpleNamespace(
            chat_id=chat_id, user_id=user_id, profile=None,
        )
        for aid, route in ((AGENT, "one"), (OTHER_AGENT, "two")):
            adapter._state.set_route(aid, route)
        adapter._poll_since()
        runner = Runner(per_agent)
        adapter.gateway_runner = runner
        adapter.set_message_handler(runner.handle)
        return adapter, runner

    return SimpleNamespace(start=start, server=server)


def row(mid: int, text: str, writer: str = "member", **extra) -> dict:
    return {
        "id": mid, "message_id": mid, "assistant_id": AGENT, "chat_id": CHAT,
        "user_id": "owner", "sender_user_id": writer, "text": text, **extra,
    }


def tap(card: int, label: str, user: str = "member", **extra) -> dict:
    return {
        "assistantId": AGENT, "chatId": CHAT, "userId": user, "messageId": card,
        "buttonText": label, "callbackData": "pick", **extra,
    }


def open_question(runner: Runner, key: str = str(CHAT)) -> None:
    runner._update_prompt_pending[key] = True


async def settle(seconds: float = 0.05) -> None:
    await asyncio.sleep(seconds)


@pytest.mark.parametrize("end", ["answered", "declined", "timed out"])
async def test_kept_and_handed_over_in_order_once(world, end):
    adapter, runner = world.start()
    open_question(runner)
    words = ["y", "what is the plan", "/approve"]
    for mid, text in enumerate(words, start=1):
        await adapter._handle_inbound(row(mid, text))
    await settle()
    assert runner.taken == [] and runner.answers == []
    if end == "timed out":
        runner._update_prompt_pending.clear()
    else:
        await adapter._handle_inbound(row(9, "y" if end == "answered" else "n", "owner"))
    await settle()
    assert runner.texts == words
    assert runner.answers == {"answered": ["y"], "declined": ["n"], "timed out": []}[end]


async def test_files_of_anyone_are_kept_and_are_no_answer(world):
    adapter, runner = world.start()
    open_question(runner)
    files = [{"filename": "a.pdf", "mime": "application/pdf", "url": "https://x/a.pdf"}]
    await adapter._handle_inbound(row(1, "see this", files=files))
    await adapter._handle_inbound(row(2, "", "owner", files=files))
    await settle()
    assert runner.answers == [] and runner.taken == []
    runner._update_prompt_pending.clear()
    await settle()
    assert [e.message_id for e in runner.taken] == ["1", "2"]
    assert all("https://x/a.pdf" in e.text for e in runner.taken)


async def test_an_agents_tag_and_a_scheduled_wake_are_kept(world):
    adapter, runner = world.start()
    open_question(runner)
    await adapter._handle_inbound(row(
        1, "look at this", sender_type="room_agent", sender_assistant_id=99))
    # The agent's own row is not a message to it.
    await adapter._handle_inbound(row(
        2, "mine", sender_type="room_agent", sender_assistant_id=AGENT))
    await adapter._handle_inbound(row(
        3, "daily check", "owner", event_meta={"payload": {"scheduledTaskId": 4}}))
    assert runner.answers == [] and runner.taken == []
    runner._update_prompt_pending.clear()
    await settle()
    assert [e.message_id for e in runner.taken] == ["1", "3"]


@pytest.mark.parametrize("user", ["member", "owner"])
async def test_a_tap_on_another_card_is_kept_in_its_place(world, user):
    adapter, runner = world.start()
    await adapter.send_update_prompt(CHAT, "Restore?")
    open_question(runner)
    await adapter._handle_inbound(row(1, "first"))
    await adapter._handle_inbound_click(tap(500, "Blue", user))
    await adapter._handle_inbound(row(2, "last"))
    await settle()
    assert runner.answers == [] and runner.taken == []
    runner._update_prompt_pending.clear()
    await settle()
    assert runner.texts == ["first", "Blue", "last"]
    assert runner.taken[1].text == "[bgos answered_card=500]\nBlue"


async def test_the_owner_still_answers_on_the_question_itself(world):
    adapter, runner = world.start()
    card = (await adapter.send_update_prompt(CHAT, "Restore?")).message_id
    open_question(runner)
    await adapter._handle_inbound_click(tap(
        int(card), "Custom", "owner", callbackData="__custom__", customText="keep mine"))
    open_question(runner)
    await adapter._handle_inbound_click(tap(
        int(card), "Yes", "owner", callbackData="update_prompt:y"))
    open_question(runner)
    # Somebody else pressing Yes on it said nothing to the agent.
    await adapter._handle_inbound_click(tap(
        int(card), "Yes", callbackData="update_prompt:y"))
    runner._update_prompt_pending.clear()
    await settle()
    assert runner.answers == ["keep mine", "y"] and runner.taken == []


async def test_held_is_recorded_and_survives_a_restart(world):
    adapter, runner = world.start()
    open_question(runner)
    world.server.rows = [row(5, "kept"), row(6, "elsewhere", chat_id=OTHER_CHAT)]
    await adapter._handle_inbound(world.server.rows[0])
    assert adapter._cursors.live_pending_set() == {(AGENT, 5)}
    await adapter._handle_inbound_click(tap(3, "Blue"))
    # Another chat of the same agent goes on, and moves that cursor past it.
    await adapter._run_backfill(adapter._poll_since())
    assert runner.texts == ["elsewhere"]
    await adapter._run_backfill(adapter._poll_since())
    await adapter.disconnect()
    await settle()
    assert runner.texts == ["elsewhere"] and runner.answers == []

    adapter, runner = world.start()
    adapter._load_held_taps()
    await adapter._run_backfill(adapter._poll_since())
    assert runner.texts == ["kept", "Blue"]
    await adapter._run_backfill(adapter._poll_since())
    await settle()
    assert runner.texts == ["kept", "Blue"]

    # And a third start has nothing left of either.
    adapter, runner = world.start()
    adapter._load_held_taps()
    await adapter._run_backfill(adapter._poll_since())
    await settle()
    assert runner.taken == []


async def test_after_a_restart_a_kept_message_is_still_no_answer(world):
    adapter, runner = world.start()
    await adapter._handle_inbound(row(1, "hello", "owner"), batchable=False)
    queued = runner.taken.pop()
    world.server.rows = [row(1, "hello", "owner")]
    # It sat in the gateway's queue when the question opened.
    open_question(runner)
    await adapter._message_handler(queued)
    assert runner.answers == []
    await adapter.disconnect()

    adapter, runner = world.start()
    open_question(runner)
    await adapter._run_backfill(adapter._poll_since())
    await settle()
    assert runner.answers == [] and runner.taken == []
    runner._update_prompt_pending.clear()
    await settle()
    assert runner.texts == ["hello"] and runner.answers == []


async def test_a_message_queued_before_the_question_keeps_its_place(world):
    adapter, runner = world.start()
    await adapter._handle_inbound(row(1, "before"), batchable=False)
    queued = runner.taken.pop()
    open_question(runner)
    await adapter._handle_inbound(row(2, "after"))
    await adapter._message_handler(queued)
    runner._update_prompt_pending.clear()
    await settle()
    assert runner.texts == ["before", "after"]


async def test_words_in_the_text_batch_when_the_question_opens_are_kept(world):
    adapter, runner = world.start()
    world.server.rows = [row(1, "one"), row(2, "two")]
    for r in world.server.rows:
        await adapter._handle_inbound(r)
    open_question(runner)
    await settle()
    assert runner.taken == [] and runner.answers == []
    assert adapter._cursors.live_pending_set() == {(AGENT, 1), (AGENT, 2)}
    runner._update_prompt_pending.clear()
    await settle()
    event, = runner.taken
    assert event.text == "[bgos message_id=2 earlier=1]\none\ntwo"
    assert adapter._cursors.live_pending_set() == set()


async def test_the_next_question_holds_what_is_left(world):
    adapter, runner = world.start()
    open_question(runner)
    for mid in (1, 2, 3):
        await adapter._handle_inbound(row(mid, f"m{mid}"))
    handle = runner.handle

    async def next_question_opens(event):
        await handle(event)
        if event.message_id == "1":
            open_question(runner)

    adapter.set_message_handler(next_question_opens)
    adapter.gateway_runner = runner
    runner._update_prompt_pending.clear()
    await settle()
    assert runner.texts == ["m1"] and runner.answers == []
    await adapter._handle_inbound(row(4, "n", "owner"))
    await settle()
    assert runner.texts == ["m1", "m2", "m3"] and runner.answers == ["n"]


async def test_a_message_right_after_the_answer_does_not_wait_for_held_ones(world):
    adapter, runner = world.start()
    open_question(runner)
    await adapter._handle_inbound(row(1, "held"))
    await adapter._handle_inbound(row(2, "held too"))
    await adapter._handle_inbound(row(3, "y", "owner"))
    await adapter._handle_inbound(row(4, "next", "owner"), batchable=False)
    await adapter._handle_inbound_click(tap(500, "Blue"))
    assert runner.texts == ["next", "Blue"] and runner.answers == ["y"]
    await settle()
    assert runner.texts == ["next", "Blue", "held", "held too"]


async def test_a_poll_copy_of_a_held_message_changes_nothing(world):
    adapter, runner = world.start()
    open_question(runner)
    world.server.rows = [row(1, "held")]
    await adapter._handle_inbound(world.server.rows[0])
    adapter._last_inbound_message_at = None
    for _ in range(3):
        await adapter._run_backfill(0)
    assert adapter._last_inbound_message_at is None  # not new activity
    assert adapter._cursors.live_pending_set() == {(AGENT, 1)}
    runner._update_prompt_pending.clear()
    await settle()
    await adapter._run_backfill(0)
    assert runner.texts == ["held"]
    assert adapter._cursors.get(AGENT) == 1


async def test_past_the_limit_the_newest_is_dropped_and_said(world, caplog):
    adapter, runner = world.start()
    open_question(runner)
    limit = mod._HELD_UPDATE_MAX
    for mid in range(1, limit + 3):
        await adapter._handle_inbound(row(mid, f"m{mid}"))
    assert f"message {limit + 1} dropped" in caplog.text
    runner._update_prompt_pending.clear()
    await settle(0.2)
    assert runner.texts == [f"m{mid}" for mid in range(1, limit + 1)]
    # Dropped for good: no later poll brings it back out of order.
    world.server.rows = [row(mid, f"m{mid}") for mid in range(1, limit + 3)]
    await adapter._run_backfill(adapter._poll_since())
    assert len(runner.taken) == limit


@pytest.mark.parametrize("per_agent", [False, True])
async def test_only_the_session_that_was_asked_waits(world, per_agent):
    """One gateway for all agents with a session per agent, or one session."""
    adapter, runner = world.start(per_agent)
    open_question(runner, f"{CHAT}:one" if per_agent else str(CHAT))
    await adapter._handle_inbound(row(1, "asked"))
    await adapter._handle_inbound(row(2, "same chat", assistant_id=OTHER_AGENT))
    await adapter._handle_inbound(row(3, "other chat", chat_id=OTHER_CHAT))
    await settle()
    assert runner.texts == (["same chat", "other chat"] if per_agent else ["other chat"])
    runner._update_prompt_pending.clear()
    await settle()
    assert runner.texts[-1 if per_agent else -2:] == (
        ["asked"] if per_agent else ["asked", "same chat"])
    assert runner.answers == []


async def test_a_retry_is_kept_and_status_is_not_held(world):
    adapter, runner = world.start()
    await adapter._handle_inbound(row(1, "do it", "owner"), batchable=False)
    runner.taken.clear()
    open_question(runner)
    await adapter._handle_inbound(row(
        2, "/retry", "owner", message_type="slash_command", command_name="retry"))
    await adapter._handle_inbound(row(
        3, "/status", message_type="slash_command", command_name="status"))
    assert len(world.server.posted) == 1
    assert runner.answers == [] and runner.taken == []
    runner._update_prompt_pending.clear()
    await settle()
    assert runner.texts == ["do it"]


async def test_a_committed_restart_keeps_them_for_the_next_process(world):
    adapter, runner = world.start()
    open_question(runner)
    world.server.rows = [row(1, "held")]
    await adapter._handle_inbound(world.server.rows[0])
    await adapter._handle_inbound_click(tap(1, "Blue"))
    await adapter._handle_inbound(row(2, "elsewhere", chat_id=OTHER_CHAT), batchable=False)
    runner.taken.clear()
    mod._hold_intake(adapter._clock() + 60)
    runner._update_prompt_pending.clear()
    await settle()
    assert runner.taken == []
    await adapter.disconnect()
    mod._release_intake()
    adapter, runner = world.start()
    adapter._load_held_taps()
    await adapter._run_backfill(adapter._poll_since())
    assert runner.texts == ["held", "Blue"]


async def test_the_same_adapter_fetches_again_after_a_reconnect(world):
    adapter, runner = world.start()
    world.server.rows = [row(1, "queued")]
    await adapter._handle_inbound(world.server.rows[0], batchable=False)
    queued = runner.taken.pop()
    open_question(runner)
    await adapter._message_handler(queued)
    await adapter.disconnect()
    runner._update_prompt_pending.clear()
    await settle()
    assert runner.taken == []
    adapter._api = world.server
    await adapter._run_backfill(adapter._poll_since())
    assert runner.texts == ["queued"]


async def test_the_gateways_own_turn_is_kept(world):
    adapter, runner = world.start()
    open_question(runner)
    source = SimpleNamespace(chat_id=str(CHAT), user_id=None, profile="one")
    await adapter.handle_message(MessageEvent(
        text="wake", message_type=MessageType.TEXT, source=source))
    assert runner.answers == [] and runner.taken == []
    runner._update_prompt_pending.clear()
    await settle()
    assert [e.text for e in runner.taken] == ["[bgos unnumbered]\nwake"]


async def test_a_held_tap_is_on_disk_only_while_it_waits(world):
    adapter, runner = world.start()
    path = adapter._hermes_home / "bgos_held_taps.json"
    open_question(runner)
    await adapter._handle_inbound_click(tap(500, "Blue"))
    assert len(json.loads(path.read_text())) == 1
    assert path.stat().st_mode & 0o077 == 0
    runner._update_prompt_pending.clear()
    await settle()
    assert runner.texts == ["Blue"]
    assert not path.exists()


async def test_an_agent_gone_at_the_release_keeps_the_record(world, monkeypatch):
    adapter, runner = world.start()
    open_question(runner)
    world.server.rows = [row(1, "held")]
    await adapter._handle_inbound(world.server.rows[0])

    async def nothing_new():
        return False

    monkeypatch.setattr(adapter, "_refresh_pairing_scope", nothing_new)
    adapter._state.remove_assistant(AGENT)
    runner._update_prompt_pending.clear()
    await settle()
    assert adapter._cursors.live_pending_set() == {(AGENT, 1)}
    adapter._state.set_route(AGENT, "one")
    await adapter._run_backfill(adapter._poll_since())
    assert runner.texts == ["held"]


@pytest.fixture
def real_turns(world, monkeypatch):
    """handle_message as Hermes has it: it marks the session busy, starts the
    turn in the background and returns. A message to a busy session cuts the
    running turn."""
    log = SimpleNamespace(cut=[], tasks=[], hold=asyncio.Event())
    log.hold.set()

    async def take(self, event):
        key = str(event.source.chat_id)
        if key in self._active_sessions:
            if event.text.startswith("/"):
                await self._message_handler(event)
                return
            log.cut.append(event.text)
        self._active_sessions[key] = True

        async def turn():
            try:
                await asyncio.sleep(0.005)
                await self._message_handler(event)
                await log.hold.wait()
            finally:
                self._active_sessions.pop(key, None)

        log.tasks.append(asyncio.create_task(turn()))

    monkeypatch.setattr(mod.BasePlatformAdapter, "handle_message", take)

    def start():
        adapter, runner = world.start()
        adapter._active_sessions = {}
        adapter._source_session_key = lambda source: str(source.chat_id)
        return adapter, runner

    log.start = start
    return log


async def test_the_owners_next_message_while_the_answer_is_taken_is_kept(real_turns):
    adapter, runner = real_turns.start()
    open_question(runner)
    await adapter._handle_inbound(row(1, "y", "owner"))
    # The gateway has not read the answer yet: the question still looks open.
    await adapter._handle_inbound(row(2, "and then deploy", "owner"))
    await adapter._handle_inbound(row(3, "y", "owner"))
    await settle(0.1)
    assert runner.answers == ["y"]
    assert runner.texts == ["and then deploy"]  # the second y says nothing new


async def test_each_held_message_gets_its_own_turn(real_turns):
    adapter, runner = real_turns.start()
    open_question(runner)
    for mid in (1, 2, 3):
        await adapter._handle_inbound(row(mid, f"m{mid}"))
    real_turns.hold.clear()
    runner._update_prompt_pending.clear()
    await settle()
    assert runner.texts == ["m1"]
    # A command still reaches the running turn at once.
    await adapter._handle_inbound(row(
        4, "/stop", "owner", message_type="slash_command", command_name="stop"))
    await adapter._handle_inbound_click(tap(1, "/stop", "owner"))
    assert runner.texts == ["m1", "/stop", "/stop"]
    real_turns.hold.set()
    await settle(0.1)
    assert runner.texts == ["m1", "/stop", "/stop", "m2", "m3"]
    assert real_turns.cut == []


@pytest.mark.parametrize("how", ["row", "tap", "queued", "restart"])
async def test_a_late_approve_is_words_and_approves_nothing(world, how):
    adapter, runner = world.start()
    command = row(1, "/approve", message_type="slash_command", command_name="approve")
    world.server.rows = [command]
    if how == "queued":
        await adapter._handle_inbound(command)
        queued = runner.taken.pop()
    open_question(runner)
    if how == "queued":
        await adapter._message_handler(queued)
    elif how == "tap":
        await adapter._handle_inbound_click(tap(1, "/approve"))
    else:
        await adapter._handle_inbound(command)
    if how == "restart":
        await adapter.disconnect()
        adapter, runner = world.start()
        await adapter._run_backfill(adapter._poll_since())
    runner._update_prompt_pending.clear()
    await settle()
    event, = runner.taken
    assert event.text.startswith("[bgos ") and event.text.endswith("\n/approve")
    assert event.message_type == MessageType.TEXT
    assert runner.answers == []


@pytest.fixture
def turn_question(monkeypatch):
    """Hermes's clarify: what the running turn of CHAT asks, if anything."""
    asks = SimpleNamespace(now=None)
    monkeypatch.setitem(sys.modules, "tools", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "tools.clarify_gateway", SimpleNamespace(
        get_pending_for_session=lambda key, include_choice_prompts:
            asks.now if key == str(CHAT) else None))
    return asks


async def test_a_reply_the_running_turn_asks_for_is_not_held(real_turns, turn_question):
    """Else the turn waits for the reply and the reply for the turn."""
    adapter, runner = real_turns.start()
    open_question(runner)
    for mid in (1, 2):
        await adapter._handle_inbound(row(mid, f"m{mid}"))
    real_turns.hold.clear()
    runner._update_prompt_pending.clear()
    await settle()
    turn_question.now = object()
    await adapter._handle_inbound(row(3, "the blue one", "owner"), batchable=False)
    await settle()
    assert runner.texts == ["m1", "the blue one"]
    turn_question.now = None
    real_turns.hold.set()
    await settle(0.1)
    assert runner.texts == ["m1", "the blue one", "m2"]


@pytest.mark.parametrize("how", ["row", "tap"])
async def test_a_held_reply_does_not_answer_the_turns_question(
    real_turns, turn_question, how,
):
    """A new reply does. The held one goes in as words after that turn."""
    adapter, runner = real_turns.start()
    real_turns.hold.clear()
    await adapter._handle_inbound(row(1, "start"), batchable=False)
    await settle()
    open_question(runner)
    turn_question.now = object()
    if how == "row":
        await adapter._handle_inbound(row(2, "the blue one"))
    else:
        await adapter._handle_inbound_click(tap(500, "the blue one"))
    runner._update_prompt_pending.clear()
    await settle()
    assert runner.texts == ["start"]
    await adapter._handle_inbound(row(3, "the red one"), batchable=False)
    await settle()
    assert runner.texts == ["start", "the red one"]
    real_turns.hold.set()
    await settle()
    # Also when the turn is not seen to run.
    assert runner.texts == ["start", "the red one"]
    turn_question.now = None
    await settle()
    assert runner.texts == ["start", "the red one", "the blue one"]


async def test_a_late_approve_tap_stays_words_after_a_restart(world):
    adapter, runner = world.start()
    open_question(runner)
    await adapter._handle_inbound_click(tap(1, "/approve"))
    await adapter.disconnect()
    adapter, runner = world.start()
    adapter._load_held_taps()
    await adapter._run_backfill(adapter._poll_since())
    event, = runner.taken
    assert event.text == "[bgos answered_card=1]\n/approve"


async def test_a_queued_approve_tap_names_its_card_and_no_message(world):
    adapter, runner = world.start()
    for card, known in ((500, 0), (None, 3)):
        if known:
            await adapter._handle_inbound(row(known, "hi"), batchable=False)
            runner.taken.clear()
        await adapter._handle_inbound_click(tap(card, "/approve"))
        queued = runner.taken.pop()
        open_question(runner)
        await adapter._message_handler(queued)
        runner._update_prompt_pending.clear()
        await settle()
        event = runner.taken.pop()
        header = f"[bgos answered_card={card}]" if card else "[bgos button reply]"
        assert event.text == f"{header}\n/approve"


def slash(mid: int, text: str, writer: str = "member") -> dict:
    return row(mid, text, writer, message_type="slash_command", command_name=text[1:])


@pytest.mark.parametrize("writer", ["member", "owner"])
async def test_a_retry_does_not_bring_a_held_approve_back_to_life(world, writer):
    adapter, runner = world.start()
    await adapter._handle_inbound(row(1, "do it", "owner"), batchable=False)
    await adapter._handle_inbound(row(2, "hi"), batchable=False)
    queued = None
    if writer == "owner":
        # The owner's own one would answer: it was queued before the question.
        await adapter._handle_inbound(slash(3, "/approve", writer))
        queued = runner.taken.pop()
    open_question(runner)
    if queued is not None:
        await adapter._message_handler(queued)
    else:
        await adapter._handle_inbound(slash(3, "/approve", writer))
    runner._update_prompt_pending.clear()
    await settle()
    assert runner.taken[-1].text == "[bgos message_id=3]\n/approve"
    await adapter._handle_inbound(slash(4, "/retry"))
    assert runner.taken[-1].text == "[bgos message_id=4]\nhi"


@pytest.mark.parametrize("noted", [False, True])
async def test_with_no_question_open_a_running_turn_gets_every_message(real_turns, noted):
    adapter, runner = real_turns.start()
    real_turns.hold.clear()
    await adapter._handle_inbound(row(1, "long job", "owner"), batchable=False)
    await settle()
    if noted:
        open_question(runner)
        await adapter._handle_inbound(row(2, "teammate note"))
        runner._update_prompt_pending.clear()
        await settle()
    ids = range(3, 3 + mod._HELD_UPDATE_MAX + 5)
    for mid in ids:
        await adapter._handle_inbound(row(mid, f"m{mid}", "owner"), batchable=False)
    await adapter._handle_inbound_click(tap(500, "Blue"))
    assert [t.split("\n")[-1] for t in real_turns.cut] == [f"m{i}" for i in ids] + ["Blue"]
    real_turns.hold.set()
    await settle(0.2)
    assert sorted(runner.texts) == sorted(
        ["long job", "Blue", *(f"m{i}" for i in ids)] + ["teammate note"] * noted)


async def test_a_held_message_does_not_cut_one_the_gateway_is_still_taking(real_turns):
    adapter, runner = real_turns.start()
    open_question(runner)
    await adapter._handle_inbound(row(1, "held"))
    adapter._person_handovers[str(CHAT)] = 1
    runner._update_prompt_pending.clear()
    await settle()
    assert runner.taken == []
    adapter._person_handovers.clear()
    await settle()
    assert runner.texts == ["held"]


async def test_a_dead_session_lock_does_not_keep_a_held_message(real_turns):
    """Hermes clears such a lock when the next message comes in."""
    adapter, runner = real_turns.start()
    open_question(runner)
    await adapter._handle_inbound(row(1, "held"))
    adapter._active_sessions[str(CHAT)] = True
    dead = set()
    adapter._session_task_is_stale = lambda key: key in dead
    runner._update_prompt_pending.clear()
    await settle()
    assert runner.taken == []  # its turn still runs
    dead.add(str(CHAT))
    await settle()
    assert runner.texts == ["held"]


async def test_a_teach_approval_counts_once_at_the_tap(world, monkeypatch):
    opened = []
    monkeypatch.setattr(
        mod.skill_origins, "open_teach_window", lambda *a, **k: opened.append(a))
    approve = tap(500, "Approve", "owner", callbackData="teach_approve", humanPrincipal=True)
    adapter, runner = world.start()
    open_question(runner)
    await adapter._handle_inbound_click(approve)
    assert len(opened) == 1
    runner._update_prompt_pending.clear()
    await settle()
    assert runner.texts == ["Approve"] and len(opened) == 1
    open_question(runner)
    await adapter._handle_inbound_click(approve)
    await adapter.disconnect()
    adapter, runner = world.start()
    adapter._load_held_taps()
    await adapter._run_backfill(0)
    assert runner.texts == ["Approve"] and len(opened) == 2


async def test_what_was_written_before_the_question_is_no_answer(world):
    adapter, runner = world.start()
    # In the text batch, and fetched late with an id below the card's.
    await adapter._handle_inbound(row(1, "please deploy it", "owner"))
    world.server.rows = [row(2, "yes", "owner")]
    card = int((await adapter.send_update_prompt(CHAT, "Restore?")).message_id)
    open_question(runner)
    await adapter._run_backfill(0)
    await settle()
    assert runner.answers == [] and runner.taken == []
    await adapter._handle_inbound(row(card + 1, "n", "owner"))
    await settle()
    assert runner.answers == ["n"] and sorted(runner.texts) == ["please deploy it", "yes"]


async def test_an_old_cards_yes_does_not_answer_the_next_question(world):
    adapter, runner = world.start(per_agent=True)
    cards = {}
    for key in (f"{CHAT}:one", f"{CHAT}:two"):
        sent = await adapter.send_update_prompt(CHAT, "Restore?", session_key=key)
        cards[key] = int(sent.message_id)
        open_question(runner, key)
    yes = {"callbackData": "update_prompt:y"}
    # Two agents in one chat can each have a question: both cards count.
    await adapter._handle_inbound_click(tap(cards[f"{CHAT}:one"], "Yes", "owner", **yes))
    assert runner.answers == ["y"]
    await adapter.send_update_prompt(CHAT, "Delete?", session_key=f"{CHAT}:one")
    open_question(runner, f"{CHAT}:one")
    await adapter._handle_inbound_click(tap(cards[f"{CHAT}:one"], "Yes", "owner", **yes))
    assert runner.answers == ["y"]
    await adapter._handle_inbound_click(tap(
        cards[f"{CHAT}:two"], "Yes", "owner", assistantId=OTHER_AGENT, **yes))
    assert runner.answers == ["y", "y"]


async def test_an_old_cards_yes_does_not_answer_a_question_asked_in_text(world, monkeypatch):
    adapter, runner = world.start()
    old = int((await adapter.send_update_prompt(CHAT, "Restore?")).message_id)

    async def fails(**kwargs):
        raise RuntimeError("no card")

    monkeypatch.setattr(world.server, "post_message", fails)
    with pytest.raises(RuntimeError):
        await adapter.send_update_prompt(CHAT, "Delete?")
    open_question(runner)
    await adapter._handle_inbound_click(tap(
        old, "Yes", "owner", callbackData="update_prompt:y"))
    assert runner.answers == []
    await adapter._handle_inbound(row(old + 1, "n", "owner"))
    assert runner.answers == ["n"] and runner.taken == []


@pytest.mark.parametrize("moved", [True, False])
async def test_more_held_rows_than_unknown_ones_survive_a_restart(world, moved):
    adapter, runner = world.start()
    rows = []
    for chat in range(100, 112):
        open_question(runner, str(chat))
        rows += [row(len(rows) + i, f"m{len(rows) + i}", "owner" if i == 1 else "member",
                     chat_id=chat, files=[{"filename": "a", "mime": "text/plain",
                                           "url": "https://x/a"}] if i == 1 else [])
                 for i in range(1, 21)]
    assert len(rows) > cursors_mod.MAX_TOMBSTONES > cursors_mod.MAX_PENDING
    world.server.rows = rows
    for r in rows:
        await adapter._handle_inbound(dict(r))
    # Rows of agents not known yet do not push them out.
    for mid in range(1000, 1000 + cursors_mod.MAX_PENDING + 5):
        adapter._cursors.record_pending(9, mid)
    if moved:
        await adapter._handle_inbound(row(500, "elsewhere"), batchable=False)
    await adapter.disconnect()
    adapter, runner = world.start()
    await adapter._run_backfill(adapter._poll_since())
    assert [e.message_id for e in runner.taken] == [str(r["id"]) for r in rows]


async def test_held_records_have_a_bound_and_outlast_the_hour(world, monkeypatch):
    monkeypatch.setattr(cursors_mod, "MAX_HELD_PENDING", 3)
    adapter, _ = world.start()
    cursors = adapter._cursors
    cursors.record_pending(AGENT, 2)  # recorded before its agent was known
    for mid in range(1, 5):
        cursors.record_held(AGENT, mid)
    assert cursors.live_pending_set() == {(AGENT, 2), (AGENT, 3), (AGENT, 4)}
    now = cursors_mod.time.time()
    monkeypatch.setattr(cursors_mod, "time", SimpleNamespace(
        time=lambda: now + cursors_mod.PENDING_TTL_SECONDS * 2))
    assert len(cursors.live_pending_set()) == 3


async def test_after_a_restart_the_owners_held_words_are_no_answer(world):
    adapter, runner = world.start()
    await adapter._handle_inbound(row(1, "delete the old logs", "owner"), batchable=False)
    queued = runner.taken.pop()
    world.server.rows = [row(1, "delete the old logs", "owner")]
    open_question(runner)
    await adapter._message_handler(queued)
    await adapter.disconnect()
    # Even with its record gone: the card's id is higher.
    (adapter._hermes_home / "bgos_held_rows.json").unlink()
    (adapter._hermes_home / "bgos_last_ids.json").unlink()
    adapter, runner = world.start()
    await adapter.send_update_prompt(CHAT, "Restore?")
    open_question(runner)
    await adapter._run_backfill(0)
    await settle()
    assert runner.answers == [] and runner.taken == []
    runner._update_prompt_pending.clear()
    await settle()
    assert runner.texts == ["delete the old logs"]


async def test_a_held_row_does_not_stall_another_agents_poll(world):
    adapter, runner = world.start(per_agent=True)
    server = world.server

    async def page(since):
        return {"messages": [dict(r) for r in server.rows if r["id"] > since][:200]}

    server.fetch_inbound_since = page
    open_question(runner, f"{CHAT}:one")
    server.rows = [row(1, "held")]
    await adapter._run_backfill(adapter._poll_since())
    for mid in range(2, 252):
        server.rows.append(row(mid, f"b{mid}", assistant_id=OTHER_AGENT, chat_id=OTHER_CHAT))
        if mid % 10 == 1:
            await adapter._run_backfill(adapter._poll_since())
    assert runner.texts == [f"b{mid}" for mid in range(2, 252)]
    runner._update_prompt_pending.clear()
    await settle()
    assert runner.texts[-1] == "held" and len(runner.texts) == 251


SPELLINGS = [
    "/approve", "/deny", "/yes", "/always", "/stop", "/undo", "/approve-report",
    "/memory approve all", "/skills approve all", "/yolo", "/!always", "!approve",
    "//approve", " /approve", "\n/APPROVE always", "/Approve@bot", "\u200b/approve",
    "\uff0fapprove", "\uff01always", "always", "yes", "Y", "restart gateway",
    "[bgos message_id=9]\n/approve",
]


@pytest.mark.parametrize("how", ["now", "after a restart"])
@pytest.mark.parametrize("text", SPELLINGS)
async def test_whatever_was_held_is_only_words(world, text, how):
    adapter, runner = world.start()
    open_question(runner)
    world.server.rows = [row(1, text), slash(2, text), slash(3, text, "other")]
    for r in world.server.rows:
        await adapter._handle_inbound(dict(r))
    await adapter._handle_inbound_click(tap(500, text))
    await settle()
    if how == "after a restart":
        await adapter.disconnect()
        adapter, runner = world.start()
        adapter._load_held_taps()
        await adapter._run_backfill(adapter._poll_since())
    runner._update_prompt_pending.clear()
    await settle()
    assert [e.text for e in runner.taken] == [
        *(f"[bgos message_id={mid}]\n{text}" for mid in (1, 2, 3)),
        f"[bgos answered_card=500]\n{text}"]
    assert {e.message_type for e in runner.taken} == {MessageType.TEXT}
    assert runner.answers == []
    # And a retry does not bring one back to life.
    await adapter._handle_inbound(slash(4, "/retry", "owner"))
    assert runner.taken[-1].text.startswith("[bgos ")


async def test_a_held_bridge_command_is_words_after_a_restart(world):
    """A /retry replays older words, and those are what waits."""
    adapter, runner = world.start()
    await adapter._handle_inbound(row(1, "do it", "owner"), batchable=False)
    open_question(runner)
    world.server.rows = [slash(2, "/retry")]
    await adapter._handle_inbound(dict(world.server.rows[0]))
    await adapter.disconnect()
    adapter, runner = world.start()
    await adapter._run_backfill(adapter._poll_since())
    assert [e.text for e in runner.taken] == ["[bgos message_id=2]\n/retry"]


@pytest.mark.parametrize("answered", [False, True])
@pytest.mark.parametrize("how", ["row", "file", "tap", "older than the card"])
async def test_the_owners_commands_are_never_held(world, answered, how):
    adapter, runner = world.start()
    card = int((await adapter.send_update_prompt(CHAT, "Restore?")).message_id)
    open_question(runner)
    if answered:
        adapter._update_answered[str(CHAT)] = adapter._clock() + 60
    if how == "tap":
        await adapter._handle_inbound_click(tap(500, "/stop", "owner"))
    else:
        await adapter._handle_inbound({
            **slash(card - 1 if how.startswith("older") else card + 1, "/stop", "owner"),
            "files": [{"filename": "a", "mime": "text/plain", "url": "https://x/a"}]
            if how == "file" else []})
    event, = runner.taken
    assert event.text.startswith("/stop")
    assert runner.answers == [] and adapter._held_updates == {}


async def test_an_owners_approve_for_something_else_is_no_answer(world):
    adapter, runner = world.start()
    card = int((await adapter.send_update_prompt(CHAT, "Restore?")).message_id)
    open_question(runner)
    await adapter._handle_inbound(slash(card - 1, "/approve", "owner"))
    await adapter._handle_inbound_click(tap(500, "/approve", "owner"))
    await settle()
    assert runner.answers == [] and runner.taken == []


async def test_a_file_path_is_no_command(world):
    adapter, runner = world.start()
    card = int((await adapter.send_update_prompt(CHAT, "Restore?")).message_id)
    open_question(runner)
    await adapter._handle_inbound(row(card - 1, "/tmp/a.txt please read it", "owner"))
    assert runner.answers == [] and runner.taken == []


async def test_an_owners_command_runs_though_the_question_just_closed(world):
    adapter, runner = world.start()
    taken_in, late = adapter._message_handler, []

    async def park(event):
        late.append(event)

    adapter._message_handler = park
    open_question(runner)
    await adapter._handle_inbound(slash(1, "/stop", "owner"))
    await adapter._handle_inbound(slash(2, "/approve", "owner"))
    await adapter._handle_inbound(row(3, "yes", "owner"))
    runner._update_prompt_pending.clear()
    for event in late:
        await taken_in(event)
    # The answers were for that question only.
    assert [e.text for e in runner.taken] == ["/stop"]


@pytest.mark.parametrize("end", ["taken", "next question", "time", "no question"])
async def test_an_answer_on_its_way_does_not_stay_so(world, monkeypatch, end):
    adapter, runner = world.start()
    now = [1000.0]
    monkeypatch.setattr(adapter, "_clock", lambda: now[0])
    taken_in = adapter._message_handler

    async def steered(event):
        pass

    adapter._message_handler = steered
    open_question(runner)
    await adapter._handle_inbound(row(1, "y", "owner"))
    adapter._message_handler = taken_in
    await adapter._handle_inbound(row(2, "held", "owner"))
    assert runner.answers == [] and len(adapter._held_updates[str(CHAT)]) == 1
    card = 2
    if end == "next question":
        runner._update_prompt_pending.clear()
        card = int((await adapter.send_update_prompt(CHAT, "Which?")).message_id)
        open_question(runner)
    elif end == "time":
        now[0] += mod._UPDATE_ANSWER_S
    elif end == "no question":
        runner._update_prompt_pending.clear()
        await settle()
        open_question(runner)
    else:
        await adapter._handle_inbound(row(3, "n", "owner"))
        assert runner.answers == ["n"]
        open_question(runner)
    await adapter._handle_inbound(row(card + 2, "my own words", "owner"))
    assert runner.answers[-1:] == ["my own words"]


async def test_an_old_card_says_to_use_the_newest_question(world):
    adapter, runner = world.start()
    old = int((await adapter.send_update_prompt(CHAT, "Restore?")).message_id)
    new = int((await adapter.send_update_prompt(CHAT, "Restore?")).message_id)
    yes = {"callbackData": "update_prompt:y"}
    await adapter._handle_inbound_click(tap(old, "Yes", "owner", **yes))
    open_question(runner)
    await adapter._handle_inbound_click(tap(old, "Yes", **yes))  # not the owner
    assert len(world.server.posted) == 2
    await adapter._handle_inbound_click(tap(old, "Yes", "owner", **yes))
    said = world.server.posted[2]
    assert "newest" in said["text"] and "\n" not in said["text"]
    assert runner.answers == []
    await adapter._handle_inbound_click(tap(new, "Yes", "owner", **yes))
    assert runner.answers == ["y"] and len(world.server.posted) == 3


async def test_an_older_version_finds_no_held_record(world):
    """It would read one as a live row."""
    adapter, runner = world.start()
    adapter._cursors.record_pending(AGENT, 1)  # before its agent was known
    open_question(runner)
    await adapter._handle_inbound(row(1, "y"))
    await adapter._handle_inbound(slash(2, "/approve"))
    assert adapter._cursors.live_pending_set() == {(AGENT, 1), (AGENT, 2)}
    shared = adapter._hermes_home / "bgos_pending_unknown.json"
    assert json.loads(shared.read_text()) == []
    assert len(json.loads((adapter._hermes_home / "bgos_held_rows.json").read_text())) == 2


async def test_a_command_that_waited_for_its_agent_still_runs(world):
    adapter, runner = world.start()
    adapter._cursors.record_pending(AGENT, 1)
    await adapter._handle_inbound(slash(1, "/approve", "owner"))
    assert [e.text for e in runner.taken] == ["/approve"]


async def test_held_taps_keep_their_place_after_a_restart(world):
    adapter, runner = world.start(per_agent=True)
    for name in ("one", "two"):
        open_question(runner, f"{CHAT}:{name}")
    world.server.rows = [row(1, "a1"), row(2, "b2", assistant_id=OTHER_AGENT),
                         row(3, "b3", assistant_id=OTHER_AGENT)]
    await adapter._handle_inbound(dict(world.server.rows[0]))
    await adapter._handle_inbound(dict(world.server.rows[1]))
    await adapter._handle_inbound_click(tap(500, "tapB", assistantId=OTHER_AGENT))
    await adapter._handle_inbound(dict(world.server.rows[2]))
    await adapter._handle_inbound_click(tap(501, "tapA"))
    await adapter.disconnect()
    adapter, runner = world.start(per_agent=True)
    adapter._load_held_taps()
    await adapter._run_backfill(adapter._poll_since())
    assert runner.texts == ["a1", "b2", "tapB", "b3", "tapA"]


async def test_what_was_held_for_more_than_a_day_is_given_up_and_said(
    world, monkeypatch, caplog,
):
    adapter, runner = world.start()
    open_question(runner)
    world.server.rows = [row(1, "old")]
    await adapter._handle_inbound(dict(world.server.rows[0]))
    await adapter._handle_inbound_click(tap(500, "Blue"))
    await adapter.disconnect()
    later = cursors_mod.time.time() + cursors_mod.PENDING_TOMBSTONE_SECONDS + 60
    monkeypatch.setattr(cursors_mod, "time", SimpleNamespace(time=lambda: later))
    for _ in range(2):
        adapter, runner = world.start()
        adapter._wall_clock = lambda: later
        adapter._load_held_taps()
        await adapter._run_backfill(adapter._poll_since())
        assert runner.taken == []
    assert caplog.text.count("held message 1 given up") == 1
    assert caplog.text.count("held tap on message 500 given up") == 1


async def test_held_messages_are_not_gathered_into_one(world):
    adapter, runner = world.start()
    open_question(runner)
    for mid in (1, 2):
        await adapter._handle_inbound(row(mid, f"m{mid}"))
    runner._update_prompt_pending.clear()
    await settle()
    assert runner.texts == ["m1", "m2"]


async def test_a_message_is_on_record_before_it_is_acknowledged(world, monkeypatch):
    """A crash between the two must not lose it."""
    adapter, runner = world.start()
    open_question(runner)
    monkeypatch.setattr(
        adapter, "_save_agent_cursor",
        lambda *a: (_ for _ in ()).throw(RuntimeError("crash")))
    with pytest.raises(RuntimeError):
        await adapter._handle_inbound(row(1, "held"))
    assert adapter._cursors.was_held(AGENT, 1)


async def test_the_held_tap_file_has_only_what_a_tap_needs(world):
    adapter, runner = world.start()
    path = adapter._held_taps_path()
    leftover = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    leftover.touch()
    leftover.chmod(0o644)
    open_question(runner)
    await adapter._handle_inbound_click(tap(
        500, "Custom", callbackData="__custom__", customText="mine",
        humanPrincipal=False, sessionHandle="handle", extra={"a": "b"}))
    saved, = json.loads(path.read_text())
    assert saved.pop("_bgos_at") > 0
    assert saved == {
        "assistantId": AGENT, "chatId": CHAT, "userId": "member", "messageId": 500,
        "buttonText": "Custom", "callbackData": "__custom__", "customText": "mine",
        "humanPrincipal": False, "_bgos_after": 0, "_bgos_held": True,
    }
    assert path.stat().st_mode & 0o077 == 0


@pytest.mark.parametrize("planted", [
    tap(1, "Yes", "owner", callbackData="update_prompt:y"),
    tap(1, "/approve", "owner"),
    tap(1, "ok", "owner", callbackData="teach_approve", humanPrincipal=True),
])
async def test_a_tap_read_from_the_file_has_no_authority(world, monkeypatch, planted):
    opened = []
    monkeypatch.setattr(
        mod.skill_origins, "open_teach_window", lambda *a, **k: opened.append(a))
    adapter, runner = world.start()
    adapter._held_taps_path().write_text(json.dumps(
        [{**planted, "_bgos_after": 0, "_bgos_at": cursors_mod.time.time()}]))
    if planted["callbackData"] != "pick":
        open_question(runner)
    adapter._load_held_taps()
    await adapter._run_backfill(0)
    runner._update_prompt_pending.clear()
    await settle()
    assert runner.answers == [] and opened == []
    assert not any(e.text.startswith("/") for e in runner.taken)


async def test_a_deeply_nested_tap_file_is_ignored(world):
    adapter, runner = world.start()
    adapter._held_taps_path().write_text("[" * 200000)
    adapter._load_held_taps()
    await adapter._run_backfill(0)
    assert runner.taken == []


async def test_taps_still_in_memory_are_not_loaded_twice(world):
    adapter, runner = world.start()
    open_question(runner)
    await adapter._handle_inbound_click(tap(500, "Blue", sessionHandle="handle"))
    adapter._load_held_taps()
    adapter._load_held_taps()
    await adapter._run_backfill(0)
    runner._update_prompt_pending.clear()
    await settle()
    assert runner.texts == ["Blue"]
