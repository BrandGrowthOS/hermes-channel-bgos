"""Messages held during an update question (0.32.7), on a real Hermes.

Set HERMES_REAL_ROOT to a Hermes checkout with its own venv to run these.
Without it they are skipped: CI has no Hermes. Written against 0.19.0.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = os.environ.get("HERMES_REAL_ROOT")
SOURCE = Path(__file__).resolve().parents[1] / "src"
pytestmark = pytest.mark.skipif(not ROOT, reason="HERMES_REAL_ROOT is not set")


@pytest.fixture
def real(tmp_path):
    def run(*case: str) -> dict:
        home = tmp_path / "home"
        (home / ".hermes").mkdir(parents=True)
        done = subprocess.run(
            [str(Path(ROOT) / "venv/bin/python"),
             str(Path(__file__).with_name("real_hermes_update_wait.py")), *case],
            env={"PATH": "/usr/bin:/bin", "HOME": str(home), "TMPDIR": str(tmp_path),
                 "HERMES_HOME": str(home / ".hermes"), "PYTHONDONTWRITEBYTECODE": "1",
                 "PYTHONPATH": os.pathsep.join([str(SOURCE), str(ROOT)])},
            cwd=tmp_path, capture_output=True, text=True, timeout=60,
        )
        assert done.returncode == 0, done.stderr[-3000:]
        result = json.loads(done.stdout.splitlines()[-1])
        assert result["source"].startswith(str(SOURCE))
        assert result["base"] == "gateway.platforms.base"
        return result
    return run


def test_a_held_memory_approve_approves_nothing(real):
    got = real("held_memory_approve")
    assert got["log"] == ["[bgos message_id=1]\n/memory approve all"]
    assert got["waiting"] == 1


def test_a_held_yolo_turns_nothing_on(real):
    assert real("held_yolo")["yolo"] is False


@pytest.mark.parametrize("text", [
    "/!always", "always", "!always", "/approve", "restart gateway"])
def test_a_held_confirm_word_confirms_nothing(real, text):
    got = real("held_confirm", text)
    assert got["confirmed"] == []
    assert got["log"] == [f"[bgos message_id=1]\n{text}"]


@pytest.mark.parametrize("how", ["queue", "steer", "approval"])
@pytest.mark.parametrize("answer", ["y", "tap", "keep mine"])
def test_stop_after_an_answer_stops_the_turn(real, how, answer):
    got = real("stop_after_answer", how, answer)
    said = "keep mine" if answer == "keep mine" else "y"
    assert got == {**got, "log": ["turn: long job", f"answer: {said}", "stop"],
                   "open": False}


@pytest.mark.parametrize("text,said", [
    ("yes", "y"), ("Y", "y"), ("tap", "y"), ("no", "n"), ("ok", "ok"), ("/approve", "y")])
def test_an_answer_reaches_only_the_update_question(real, text, said):
    got = real("answer_beside_an_approval", text)
    assert got["approval"] is None
    assert got["log"] == ["turn: long job", f"answer: {said}"] and not got["open"]


@pytest.mark.parametrize("text", ["yes", "tap", "/approve", "ok"])
def test_an_answer_that_comes_too_late_approves_nothing(real, text):
    got = real("question_closes_under_the_answer", text)
    assert got["approval"] is None and got["log"] == ["turn: long job"]


def test_a_held_note_waits_for_words_still_being_gathered(real):
    got = real("new_words_beside_a_held_note")
    assert got["log"] == ["job", "new words", "old note"] and got["cut"] == []


@pytest.mark.parametrize("flag", ["_draining", "_external_drain_active"])
def test_held_messages_wait_while_hermes_drains(real, flag):
    got = real("drain", flag)
    assert got["drained"] == [] and got["records"] == [2, 3]
    assert got["after"] == ["held2", "held3"]


def test_a_held_reply_does_not_answer_the_turns_own_question(real):
    got = real("held_reply_and_a_clarify")
    assert got["before"] == ["turn: long job"]
    assert got["log"] == ["turn: long job", "clarify: the red one", "turn: the blue one"]
