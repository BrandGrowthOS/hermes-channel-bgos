"""One case of test_update_wait_real_hermes.py, run by Hermes's own Python.

Real: the base class, the gateway's reading of an update answer, its busy
handler, and the approval, memory, confirm and clarify stores. Stubbed: the
agent's turn and the BGOS server. Prints one line of JSON.
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import hermes_channel_bgos.bgos_adapter as mod
from hermes_channel_bgos.config import BgosConfig

import tools.approval as approval
from gateway.config import PlatformConfig
from gateway.run import GatewayRunner

AGENT, CHAT, CARD = 7, 70, 9000
mod._HELD_TAG_POLL_S = 0.01


def row(mid: int, text: str, writer: str = "member", **extra) -> dict:
    if text.startswith("/"):
        name, _, args = text[1:].partition(" ")
        extra = {"message_type": "slash_command", "command_name": name,
                 "command_args": args, **extra}
    return {"message_id": mid, "id": mid, "assistant_id": AGENT, "chat_id": CHAT,
            "user_id": "owner", "sender_user_id": writer, "text": text, **extra}


def last_line(text: str) -> str:
    return text.split("\n")[-1]


class Api:
    def __getattr__(self, name):
        async def call(*args, **kwargs):
            return {"id": CARD}
        return call


class World:
    def __init__(self, busy_text: str = "interrupt") -> None:
        a = self.adapter = mod.BGOSAdapter(
            BgosConfig(base_url="http://127.0.0.1:9", pairing_token="pair_x"))
        a.config = PlatformConfig(enabled=True)
        a.platform = type("P", (), {"value": "bgos", "__hash__": object.__hash__})()
        a._api = Api()
        a.pairing_user_id = "owner"
        a._state.set_route(AGENT, "default")
        a._poll_since()
        self.key = a._voice_session_key(a.build_source(chat_id=str(CHAT), user_id="owner"))
        g = self.runner = object.__new__(GatewayRunner)
        g._update_prompt_pending, g._running_agents, g.adapters = {}, {}, {}
        g.session_store = None
        g._busy_input_mode, g._busy_text_mode = "interrupt", busy_text
        g._is_user_authorized = lambda source: True
        g._adapter_for_source = lambda source: a
        g._session_key_for_source = lambda source: self.key
        g._scale_to_zero_note_real_inbound = lambda: None
        self.log: list[str] = []
        self.turn = self.agent_turn
        self.stop = asyncio.Event()
        a.gateway_runner = g
        a.set_message_handler(self.handle)
        a.set_busy_session_handler(g._handle_active_session_busy_message)

    @property
    def open(self) -> bool:
        return bool(self.runner._update_prompt_pending.get(self.key))

    async def handle(self, event):
        command = event.get_command()
        if self.open and command != "stop":
            # Real: writes the answer, or cancels the question for a command.
            reply = await self.runner._handle_message(event)
            answer = (self.adapter._hermes_home / ".update_response").read_text()
            self.log.append(f"answer: {answer}")
            return reply
        if command == "stop":
            self.runner._update_prompt_pending.pop(self.key, None)
            self.log.append("stop")
            self.stop.set()
            return None
        return await self.turn(event)

    async def agent_turn(self, event):
        text = last_line(event.text)
        self.log.append(f"turn: {text}")
        if text.startswith("long"):
            try:
                await asyncio.wait_for(self.stop.wait(), 1)
            except asyncio.TimeoutError:
                self.log.append("ran to its end")

    async def ask(self) -> None:
        await self.adapter.send_update_prompt(CHAT, "Restore?", session_key=self.key)
        self.runner._update_prompt_pending[self.key] = True

    async def say(self, *args, **kwargs) -> None:
        await self.adapter._handle_inbound(row(*args, **kwargs), batchable=False)
        await asyncio.sleep(0.05)

    async def answer(self, text: str) -> None:
        if text != "tap":
            await self.say(CARD + 1, text, "owner")
            return
        await self.adapter._handle_inbound_click({
            "assistantId": AGENT, "chatId": CHAT, "userId": "owner", "messageId": CARD,
            "callbackData": "update_prompt:y", "buttonText": "Yes"})
        await asyncio.sleep(0.05)

    def close(self) -> None:
        self.runner._update_prompt_pending.clear()


async def held_memory_approve() -> dict:
    from hermes_cli.write_approval_commands import handle_pending_subcommand
    from tools import write_approval
    from tools.memory_tool import load_on_disk_store
    w = World()

    async def turn(event):
        if event.get_command() == "memory":
            handle_pending_subcommand(
                write_approval.MEMORY, event.get_command_args().split(),
                memory_store=load_on_disk_store(), set_mode_fn=None)
        w.log.append(event.text)

    w.turn = turn
    await w.ask()
    await w.say(1, "/memory approve all")
    write_approval.stage_write(
        "memory", {"action": "add", "target": "memory", "content": "asked later"},
        summary="later", origin="t")
    w.close()
    await asyncio.sleep(0.2)
    return {"log": w.log, "waiting": write_approval.pending_count("memory")}


async def held_yolo() -> dict:
    w = World()

    async def turn(event):
        if event.get_command() == "yolo":
            approval.enable_session_yolo(w.key)
        w.log.append(event.text)

    w.turn = turn
    await w.ask()
    await w.say(1, "/yolo")
    w.close()
    await asyncio.sleep(0.2)
    return {"log": w.log, "yolo": approval.is_session_yolo_enabled(w.key)}


async def held_confirm(text: str) -> dict:
    """The gateway's own code reads a slash confirm (run.py _handle_message)."""
    from tools import slash_confirm
    w = World()
    confirmed = []

    async def on_choice(choice):
        confirmed.append(choice)
        return "done"

    async def turn(event):
        if slash_confirm.get_pending(w.key):
            w.runner._running_agents_ts = {}
            try:
                await w.runner._handle_message(event)
            except Exception:
                pass  # past the confirm the stub runner has no agent to run
        w.log.append(event.text)

    w.turn = turn
    await w.ask()
    await w.say(1, text)
    slash_confirm.register(w.key, "x", "reset", on_choice)
    w.close()
    await asyncio.sleep(0.3)
    return {"log": w.log, "confirmed": confirmed}


async def stop_after_answer(how: str, answer: str) -> dict:
    w = World("queue" if how == "queue" else "interrupt")
    if how == "steer":
        async def steered(event, key):
            w.log.append(f"steered: {last_line(event.text)}")
            return True
        w.adapter.set_busy_session_handler(steered)
    await w.say(1, "long job", "owner")
    if how == "approval":
        approval._gateway_queues[w.key] = [approval._ApprovalEntry({"command": "x"})]
    await w.ask()
    await w.answer(answer)
    await w.say(CARD + 2, "/stop", "owner")
    await asyncio.sleep(1.3)
    return {"log": w.log, "open": w.open}


async def answer_beside_an_approval(text: str) -> dict:
    w = World()
    await w.say(1, "long job", "owner")
    entry = approval._ApprovalEntry({"command": "rm -rf x"})
    approval._gateway_queues[w.key] = [entry]
    await w.ask()
    await w.answer(text)
    w.stop.set()
    return {"log": w.log, "open": w.open, "approval": entry.result}


async def question_closes_under_the_answer(text: str) -> dict:
    """The answer is on its way to the handler when the question times out."""
    w = World()
    await w.say(1, "long job", "owner")
    entry = approval._ApprovalEntry({"command": "rm -rf x"})
    approval._gateway_queues[w.key] = [entry]
    await w.ask()
    recover = w.adapter._apply_topic_recovery

    def close_first(event):
        w.close()
        return recover(event)

    w.adapter._apply_topic_recovery = close_first

    async def turn(event):
        if event.get_command() == "approve":
            approval.resolve_gateway_approval(w.key, "once")
        w.log.append(event.text)

    w.turn = turn
    await w.answer(text)
    w.stop.set()
    return {"log": w.log, "approval": entry.result}


async def new_words_beside_a_held_note() -> dict:
    w = World()
    cut = []

    async def busy(event, key):
        cut.append(last_line(event.text))
        return True

    async def turn(event):
        w.log.append(last_line(event.text))
        await asyncio.sleep(0.4)

    w.adapter.set_busy_session_handler(busy)
    w.turn = turn
    await w.say(1, "job", "owner")
    await w.ask()
    await w.say(2, "old note")
    w.close()
    await asyncio.sleep(0.3)
    await w.adapter._handle_inbound(row(CARD + 1, "new words", "owner"))  # batched
    await asyncio.sleep(1.5)
    return {"log": w.log, "cut": cut}


async def drain(flag: str) -> dict:
    w = World()

    async def turn(event):
        if w.runner.__dict__.get(flag):
            w.log.append(f"refused: {last_line(event.text)}")
            return
        w.log.append(last_line(event.text))

    w.turn = turn
    await w.ask()
    for mid in (2, 3):
        await w.say(mid, f"held{mid}")
    setattr(w.runner, flag, True)
    w.close()
    await asyncio.sleep(0.3)
    drained = list(w.log)
    records = sorted(mid for _aid, mid in w.adapter._cursors.live_pending_set())
    setattr(w.runner, flag, False)
    await asyncio.sleep(0.5)
    return {"drained": drained, "records": records, "after": w.log}


async def held_reply_and_a_clarify() -> dict:
    """The running turn asks something while the update question is open."""
    from tools import clarify_gateway
    w = World()

    async def turn(event):
        pending = clarify_gateway.get_pending_for_session(
            w.key, include_choice_prompts=True)
        if pending is not None:
            clarify_gateway.resolve_text_response_for_session(w.key, event.text)
            w.log.append(f"clarify: {last_line(event.text)}")
            return
        await w.agent_turn(event)

    w.turn = turn
    await w.say(1, "long job", "owner")
    await w.ask()
    clarify_gateway.register("c1", w.key, "Which one?", None)
    await w.say(2, "the blue one")
    w.close()
    await asyncio.sleep(0.2)
    before = list(w.log)
    await w.say(CARD + 3, "the red one", "owner")
    w.stop.set()
    clarify_gateway.clear_session(w.key)
    await asyncio.sleep(0.3)
    return {"before": before, "log": w.log}


async def main() -> None:
    case = globals()[sys.argv[1]]
    result = await asyncio.wait_for(case(*sys.argv[2:]), 20)
    result["source"] = str(Path(mod.__file__).resolve())
    result["base"] = mod.BasePlatformAdapter.__module__
    print(json.dumps(result), flush=True)


if __name__ == "__main__":
    asyncio.run(main())
