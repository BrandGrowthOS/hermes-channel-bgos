"""A message sent while a gateway update question waits is kept (0.32.7).

Only the pairing owner answers the question. Everything else said in that
session meanwhile is held, never read as the answer, and handed to the agent
once and in order when the question is gone.
"""
from __future__ import annotations

import asyncio
import json
import sys
from types import SimpleNamespace

import pytest

import hermes_channel_bgos.bgos_adapter as mod
from hermes_channel_bgos.bgos_adapter import BGOSAdapter
from hermes_channel_bgos.config import BgosConfig
from tests.mocks.mock_hermes import MessageEvent, MessageType

AGENT, OTHER_AGENT, CHAT, OTHER_CHAT = 7, 8, 70, 71


class Runner:
    """The gateway's own rule: while a question is open for a session, the next
    text that reaches it is the answer (gateway/run.py, _handle_message)."""

    def __init__(self, per_agent: bool = False) -> None:
        self._update_prompt_pending: dict[str, bool] = {}
        self.per_agent = per_agent
        self.answers: list[str] = []
        self.taken: list = []

    def _session_key_for_source(self, source) -> str:
        return f"{source.chat_id}:{source.profile}" if self.per_agent else source.chat_id

    async def handle(self, event) -> None:
        key = self._session_key_for_source(event.source)
        if self._update_prompt_pending.pop(key, None):
            self.answers.append(event.text)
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


async def test_held_is_not_acknowledged_and_survives_a_restart(world):
    adapter, runner = world.start()
    open_question(runner)
    world.server.rows = [row(5, "kept"), row(6, "elsewhere", chat_id=OTHER_CHAT)]
    await adapter._handle_inbound(world.server.rows[0])
    assert adapter._cursors.get(AGENT) < 5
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


async def test_a_message_right_after_the_answer_waits_its_turn(world):
    adapter, runner = world.start()
    open_question(runner)
    await adapter._handle_inbound(row(1, "held"))
    await adapter._handle_inbound(row(2, "y", "owner"))
    await adapter._handle_inbound(row(3, "next", "owner"))
    await adapter._handle_inbound_click(tap(500, "Blue"))
    await settle()
    assert runner.texts == ["held", "next", "Blue"] and runner.answers == ["y"]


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


async def test_words_the_gateway_joined_to_an_answer_are_kept(world):
    adapter, runner = world.start()
    open_question(runner)
    taken_in = adapter._message_handler
    late = []

    async def park(event):
        late.append(event)

    adapter._message_handler = park
    await adapter._handle_inbound(row(1, "y", "owner"))
    adapter._message_handler = taken_in
    answer, = late
    # A busy gateway appends the next message's text to the queued one.
    answer.text += "\nother words"
    await adapter._message_handler(answer)
    assert runner.answers == [] and runner.taken == []
    runner._update_prompt_pending.clear()
    await settle()
    assert [e.text for e in runner.taken] == ["other words"]
    # And when the question is already gone they go straight in.
    answer.text = "y\nmore"
    await adapter._message_handler(answer)
    assert runner.taken[-1].text == "more"


async def test_the_gateways_own_turn_is_kept(world):
    adapter, runner = world.start()
    open_question(runner)
    source = SimpleNamespace(chat_id=str(CHAT), user_id=None, profile="one")
    await adapter.handle_message(MessageEvent(
        text="wake", message_type=MessageType.TEXT, source=source))
    assert runner.answers == [] and runner.taken == []
    runner._update_prompt_pending.clear()
    await settle()
    assert [e.text for e in runner.taken] == ["wake"]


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
    await adapter._handle_inbound(row(1, "held"))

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


async def test_a_reply_the_running_turn_asks_for_is_not_held(real_turns, monkeypatch):
    """Else the turn waits for the reply and the reply for the turn."""
    adapter, runner = real_turns.start()
    open_question(runner)
    for mid in (1, 2):
        await adapter._handle_inbound(row(mid, f"m{mid}"))
    real_turns.hold.clear()
    runner._update_prompt_pending.clear()
    await settle()
    asks = {str(CHAT)}
    monkeypatch.setitem(sys.modules, "tools", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "tools.clarify_gateway", SimpleNamespace(
        get_pending_for_session=lambda key, include_choice_prompts: key in asks or None))
    await adapter._handle_inbound(row(3, "the blue one", "owner"), batchable=False)
    await settle()
    assert runner.texts == ["m1", "the blue one"]
    asks.clear()
    await adapter._handle_inbound(row(4, "later", "owner"), batchable=False)
    real_turns.hold.set()
    await settle(0.1)
    assert runner.texts == ["m1", "the blue one", "m2", "later"]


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
