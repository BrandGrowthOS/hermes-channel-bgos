"""Check which messages the bridge can retry in each delivery path."""
from __future__ import annotations

import asyncio

import pytest

from hermes_channel_bgos.bgos_adapter import BGOSAdapter
from hermes_channel_bgos.config import BgosConfig


NO_RETRY = "Retry only resends ordinary messages. Send the command again to run it."
NOTHING_YET = "Nothing to retry yet"
CHAT = 42


def _adapter():
    adapter = BGOSAdapter(BgosConfig(base_url="http://x", pairing_token="pair_xyz"))
    adapter._state.set_route(7, "default")
    adapter._state.set_route(8, "second")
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


_ids = iter(range(5000, 9000))


def _row(
    text,
    *,
    user="u",
    message_type="standard",
    command_name=None,
    files=None,
    assistant=7,
):
    return {
        "assistant_id": assistant,
        "chat_id": CHAT,
        "message_id": next(_ids),
        "user_id": user,
        "text": text,
        "files": files or [],
        "message_type": message_type,
        "command_name": command_name,
        "command_args": "",
    }


async def _retry(adapter, user="u"):
    await adapter._handle_inbound(
        _row("/retry", user=user, message_type="slash_command", command_name="retry")
    )
    await asyncio.sleep(0.05)


async def test_typed_model_command_is_not_kept_for_retry():
    adapter, handled, posted = _adapter()
    await adapter._handle_inbound(_row("/model example"))
    await asyncio.sleep(0.15)
    assert len(handled) == 1
    assert adapter._state.last_user_text_by_chat.get(CHAT) is None
    await _retry(adapter)
    assert len(handled) == 1
    assert [p["text"] for p in posted] == [NO_RETRY]


@pytest.mark.parametrize("command", ["/effort high", "\\think hard", "/m x", "/fast", "/t 3"])
async def test_command_after_plain_text_clears_retry_cache(command):
    adapter, handled, posted = _adapter()
    await adapter._handle_inbound(_row("hello"))
    await asyncio.sleep(0.15)
    assert adapter._state.last_user_text_by_chat.get(CHAT) == "hello"
    await adapter._handle_inbound(_row(command))
    await asyncio.sleep(0.15)
    assert len(handled) == 2
    # Not the command, and not the message before it either.
    assert adapter._state.last_user_text_by_chat.get(CHAT) is None
    await _retry(adapter)
    assert len(handled) == 2


async def test_picked_command_after_plain_text_makes_retry_unavailable():
    adapter, handled, posted = _adapter()
    await adapter._handle_inbound(_row("plan my trip"))
    await asyncio.sleep(0.15)
    await adapter._handle_inbound(
        _row("/sample value", message_type="slash_command", command_name="sample")
    )
    await asyncio.sleep(0.05)
    assert len(handled) == 2
    await _retry(adapter)
    assert len(handled) == 2
    assert posted[-1]["text"] == NO_RETRY


async def test_command_with_files_is_not_kept_for_retry():
    """The unbatched path: a row with a file is never batched."""
    adapter, handled, posted = _adapter()
    files = [{"id": 1, "filename": "a.txt", "mime": "text/plain", "url": "https://example.invalid/a.txt"}]
    await adapter._handle_inbound(_row("/sample value", files=files))
    await asyncio.sleep(0.05)
    assert len(handled) == 1
    assert adapter._state.last_user_text_by_chat.get(CHAT) is None


async def test_a_command_row_that_skips_the_batch_is_not_kept():
    """The unbatched path again: a row replayed from the poll is handed over
    at once, typed command or not."""
    adapter, handled, posted = _adapter()
    await adapter._handle_inbound(_row("hello"), batchable=False)
    assert adapter._state.last_user_text_by_chat.get(CHAT) == "hello"
    await adapter._handle_inbound(_row("/sample value"), batchable=False)
    assert len(handled) == 2
    assert adapter._state.last_user_text_by_chat.get(CHAT) is None
    await _retry(adapter)
    assert len(handled) == 2
    assert posted[-1]["text"] == NO_RETRY


async def test_command_assembled_across_batch_fragments_is_not_kept():
    """Keep message boundaries when buffering changes the first word."""
    adapter, handled, posted = _adapter()
    await adapter._handle_inbound(_row("/"))
    await adapter._handle_inbound(_row("sample value"))
    await asyncio.sleep(0.15)
    assert len(handled) == 1
    assert handled[0].text == "/\nsample value"
    assert adapter._state.last_user_text_by_chat.get(CHAT) is None


async def test_plain_and_typed_command_in_one_batch_are_not_kept():
    """A command fragment makes the batch unavailable for retry."""
    adapter, handled, posted = _adapter()
    await adapter._handle_inbound(_row("hello"))
    await adapter._handle_inbound(_row("/sample value"))
    await asyncio.sleep(0.15)
    assert len(handled) == 1
    assert adapter._state.last_user_text_by_chat.get(CHAT) is None
    await _retry(adapter)
    assert len(handled) == 1
    assert [p["text"] for p in posted] == [NO_RETRY]


async def test_picked_command_marks_a_plain_batch_still_waiting():
    """A picked command is never batched, so it is handed off while a plain
    batch of the same chat still waits: that batch must not refill the
    cache behind the command when it flushes."""
    adapter, handled, posted = _adapter()
    await adapter._handle_inbound(_row("hello"))
    await adapter._handle_inbound(
        _row("/sample value", message_type="slash_command", command_name="sample")
    )
    await asyncio.sleep(0.15)
    assert len(handled) == 2
    assert adapter._state.last_user_text_by_chat.get(CHAT) is None


async def test_a_command_to_one_agent_marks_another_agents_waiting_batch():
    """The retry text is kept per chat, a batch per agent in the chat. A
    command to one agent must not be followed by another agent's waiting
    batch refilling the chat's cache."""
    adapter, handled, posted = _adapter()
    await adapter._handle_inbound(_row("hello", assistant=8))
    await adapter._handle_inbound(
        _row("/sample value", message_type="slash_command", command_name="sample")
    )
    await asyncio.sleep(0.15)
    assert len(handled) == 2
    assert adapter._state.last_user_text_by_chat.get(CHAT) is None


async def test_a_typed_command_marks_another_agents_waiting_batch():
    """The same for a typed command, which waits in a batch of its own: a
    long message to another agent, sent first, flushes after it (a long
    chunk waits a full second) and must not refill the cache."""
    adapter, handled, posted = _adapter()
    await adapter._handle_inbound(_row("long words " * 400, assistant=8))
    await adapter._handle_inbound(_row("/sample value"))
    await asyncio.sleep(1.3)
    assert len(handled) == 2
    assert adapter._state.last_user_text_by_chat.get(CHAT) is None
    await _retry(adapter)
    assert len(handled) == 2
    assert posted[-1]["text"] == NO_RETRY


async def test_typed_retry_is_the_bridge_retry_never_the_host_one():
    """A typed /retry (a standard row) is the bridge's /retry too. Handed on,
    the host would run its own /retry from its own transcript, which the
    bridge's rule does not reach."""
    adapter, handled, posted = _adapter()
    await adapter._handle_inbound(_row("/sample value"))
    await asyncio.sleep(0.15)
    handled.clear()
    await adapter._handle_inbound(_row("/retry"))
    await asyncio.sleep(0.15)
    assert handled == []
    assert posted[-1]["text"] == NO_RETRY
    # Plain text before it is still resent by a typed /retry.
    await adapter._handle_inbound(_row("say hello"))
    await asyncio.sleep(0.15)
    await adapter._handle_inbound(_row("  /retry"))
    await asyncio.sleep(0.15)
    assert [e.text for e in handled] == ["say hello", "say hello"]


async def test_bridge_local_retry_refuses_a_cached_command():
    """The /retry read is guarded too, however a command got into the cache."""
    adapter, handled, posted = _adapter()
    adapter._state.last_user_text_by_chat[CHAT] = "/sample value"
    await _retry(adapter)
    assert handled == []
    assert [p["text"] for p in posted] == [NO_RETRY]
    assert CHAT not in adapter._state.last_user_text_by_chat


async def test_another_person_cannot_replay_a_command_in_a_room():
    """One retry cache per chat: B's picked /retry never runs A's command."""
    adapter, handled, posted = _adapter()
    await adapter._handle_inbound(_row("/sample value", user="user_a"))
    await asyncio.sleep(0.15)
    handled.clear()
    await _retry(adapter, user="user_b")
    assert handled == []


async def test_another_agents_row_is_never_the_bridge_retry():
    """Another agent's row is never a command to this bridge: its "/retry"
    resends nothing, and it neither feeds nor empties the person's cache."""
    adapter, handled, posted = _adapter()
    await adapter._handle_inbound(_row("hello"))
    await asyncio.sleep(0.15)
    handled.clear()
    await adapter._handle_inbound({
        "assistantId": 7,
        "chatId": CHAT,
        "messageId": next(_ids),
        "userId": "u",
        "text": "/retry",
        "files": [],
        "messageType": "standard",
        "senderType": "room_agent",
        "senderAssistantId": 99,
    })
    await asyncio.sleep(0.05)
    # Handed to the agent as another agent's words, not replayed as "hello".
    assert len(handled) == 1
    assert handled[0].text != "hello"
    assert "/retry" in handled[0].text
    assert posted == []
    assert adapter._state.last_user_text_by_chat.get(CHAT) == "hello"


async def test_retry_after_new_says_nothing_to_retry_yet():
    adapter, handled, posted = _adapter()
    await adapter._handle_inbound(_row("/sample value"))
    await asyncio.sleep(0.15)
    await adapter._handle_inbound(_row("/new", message_type="slash_command", command_name="new"))
    await _retry(adapter)
    assert len(handled) == 1
    assert posted[-1]["text"].startswith(NOTHING_YET)


async def test_retry_with_nothing_sent_yet_keeps_its_own_line():
    adapter, handled, posted = _adapter()
    await _retry(adapter)
    assert handled == []
    assert len(posted) == 1
    assert posted[0]["text"].startswith(NOTHING_YET)


async def test_control_plain_text_is_still_resent():
    adapter, handled, posted = _adapter()
    await adapter._handle_inbound(_row("say hello"))
    await asyncio.sleep(0.15)
    await _retry(adapter)
    assert [e.text for e in handled] == ["say hello", "say hello"]
    assert posted == []


async def test_control_a_message_with_a_file_is_still_kept():
    adapter, handled, posted = _adapter()
    files = [{"id": 1, "filename": "a.txt", "mime": "text/plain", "url": "https://example.invalid/a.txt"}]
    await adapter._handle_inbound(_row("see this", files=files))
    await asyncio.sleep(0.05)
    assert len(handled) == 1
    kept = adapter._state.last_user_text_by_chat.get(CHAT)
    assert kept is not None and kept.startswith("see this")
    assert "a.txt" in kept


async def test_an_ordinary_message_after_a_command_makes_retry_work_again():
    adapter, handled, posted = _adapter()
    await adapter._handle_inbound(_row("/sample value"))
    await asyncio.sleep(0.15)
    await adapter._handle_inbound(_row("and now this"))
    await asyncio.sleep(0.15)
    await _retry(adapter)
    assert [e.text for e in handled] == ["/sample value", "and now this", "and now this"]
    assert posted == []


def test_may_be_command_is_the_word_rule_fail_closed():
    from hermes_channel_bgos.commands_sync import may_be_command

    for text, message_type, name in [
        ("hi", "standard", "model"),
        ("", "slash_command", None),
        ("/model", "standard", None),
        (" \\think", "standard", None),
        ("//t", "standard", None),
        ("/m x", "standard", None),
        ("\\effort high", None, None),
    ]:
        assert may_be_command(text, message_type, name) is True, (text, message_type, name)
    for text, message_type, name in [
        ("tea time", "standard", None),
        ("a /model", "standard", None),
        ("", "standard", None),
        (None, None, None),
        ("/", "standard", None),
        ("/ model", "standard", None),
        ("Your options_card card in message 5 was not shown.", "standard", None),
        ("hi", "standard", "  "),
    ]:
        assert may_be_command(text, message_type, name) is False, (text, message_type, name)


def test_is_typed_retry_is_the_word_itself():
    from hermes_channel_bgos.commands_sync import is_typed_retry

    for text in ["/retry", "  /retry", "/retry now", "\\retry", "/RETRY", "//retry\n"]:
        assert is_typed_retry(text) is True, text
    for text in ["/retrying", "retry", "a /retry", "/ retry", "/retry_all", "/retry.more", "/retry@other", "", None]:
        assert is_typed_retry(text) is False, text


async def test_retry_in_a_card_answer_uses_the_bridge_cache():
    adapter, handled, posted = _adapter()
    await adapter._handle_inbound(_row("ordinary words"), batchable=False)
    await adapter._handle_inbound_click({
        "assistantId": 7, "chatId": CHAT, "messageId": next(_ids), "userId": "u",
        "callbackData": "__custom__", "customText": "/retry",
    })
    assert [event.text for event in handled] == ["ordinary words", "ordinary words"]
    assert posted == []


async def test_older_batch_cannot_erase_newer_retry_text():
    adapter, _, _ = _adapter()
    await adapter._handle_inbound(_row("long words " * 400, assistant=8))
    await adapter._handle_inbound(_row("/queue", assistant=7), batchable=False)
    await adapter._handle_inbound(_row("latest words", assistant=7), batchable=False)
    await adapter._flush_text_batch((CHAT, 8), 0)
    assert adapter._state.last_user_text_by_chat[CHAT] == "latest words"


async def _set_pairing_names(adapter, first="recipient", route="default", second="other"):
    async def whoami():
        entry = {"assistant_id": 7, "agent_route": route}
        if first is not None:
            entry["name"] = first
        return {"assistants": [
            entry,
            {"assistant_id": 8, "agent_route": "second", "name": second},
        ]}

    adapter._api.whoami = whoami
    adapter._last_scope_refresh = 0
    await adapter._refresh_pairing_scope()


async def test_addressed_retry_uses_the_bridge_cache():
    adapter, handled, posted = _adapter()
    await _set_pairing_names(adapter)
    await adapter._handle_inbound(_row("ordinary words"), batchable=False)
    await adapter._handle_inbound(_row("/retry@RECIPIENT"), batchable=False)
    assert [event.text for event in handled] == ["ordinary words", "ordinary words"]
    assert posted == []


@pytest.mark.parametrize("command", ["retry", "new"])
@pytest.mark.parametrize("delivery", ["typed", "picked", "card"])
async def test_an_addressed_command_is_only_for_its_recipient(command, delivery):
    adapter, handled, posted = _adapter()
    await _set_pairing_names(adapter)
    await adapter._handle_inbound(_row("ordinary words"), batchable=False)
    adapter._state.conversation_by_chat[CHAT] = "current"
    if delivery == "card":
        await adapter._handle_inbound_click({
            "assistantId": 7, "chatId": CHAT, "messageId": next(_ids), "userId": "u",
            "callbackData": "__custom__", "customText": f"/{command}@other",
        })
    else:
        row = _row(f"/{command}@other") if delivery == "typed" else _row(
            "Menu selection", message_type="slash_command", command_name=f"{command}@other",
        )
        await adapter._handle_inbound(row, batchable=False)
    assert [event.text for event in handled] == ["ordinary words"]
    assert adapter._state.conversation_by_chat[CHAT] == "current"
    assert adapter._state.last_user_text_by_chat[CHAT] == "ordinary words"
    assert posted == []


async def test_a_picked_command_uses_the_current_pairing_name():
    adapter, handled, posted = _adapter()
    await _set_pairing_names(adapter, first="previous")
    await _set_pairing_names(adapter, first="current")
    adapter._state.conversation_by_chat[CHAT] = "original"
    await adapter._handle_inbound(_row("Menu selection", message_type="slash_command", command_name="new@previous"))
    assert adapter._state.conversation_by_chat[CHAT] == "original"
    await adapter._handle_inbound(_row("Menu selection", message_type="slash_command", command_name="new@current"))
    assert CHAT not in adapter._state.conversation_by_chat
    assert len(posted) == 1 and handled == []


async def test_a_command_at_the_start_of_a_burst_is_delivered_immediately():
    adapter, handled, _ = _adapter()
    await adapter._handle_inbound(_row("/sample value"))
    assert [event.text for event in handled] == ["/sample value"]
    assert not adapter._pending_text_batches


def _card(label):
    return {"assistantId": 7, "chatId": CHAT, "messageId": next(_ids),
            "userId": "u", "buttonText": label}


async def test_an_address_in_a_card_label_keeps_the_original_text():
    adapter, handled, posted = _adapter()
    body = "/node_modules/@types/x is broken"
    await adapter._handle_inbound_click(_card(body))
    assert [event.text for event in handled] == ["[Message text]\n" + body]
    assert posted == []


@pytest.mark.parametrize("card", [False, True])
async def test_a_command_for_another_recipient_logs_only_the_reason(card, caplog):
    adapter, handled, posted = _adapter()
    await _set_pairing_names(adapter)
    body = "/sample@elsewhere private words"
    row = _card(body) if card else _row(body)
    with caplog.at_level("INFO"):
        if card:
            await adapter._handle_inbound_click(row)
        else:
            await adapter._handle_inbound(row, batchable=False)
    entries = [record.getMessage() for record in caplog.records if "another recipient" in record.getMessage()]
    sent = row["messageId"] if card else row["message_id"]
    assert entries == [
        f"skipping a command addressed to another recipient message_id={sent} assistant_id=7"
    ]
    assert all(word not in caplog.text for word in ("sample", "elsewhere", "private words"))
    assert handled == [] and posted == []


@pytest.mark.parametrize("name, address, matches", [
    ("two words", "twowords", True), ("recipient", "recipient,", True),
    ("two words", "two", False), ("recipient", "recipientextra", False),
    ("recipient", "recipient,extra", False),
])
async def test_address_uses_the_whole_name(name, address, matches):
    adapter, handled, posted = _adapter()
    await _set_pairing_names(adapter, name)
    await adapter._handle_inbound(_row("ordinary words"), batchable=False)
    await adapter._handle_inbound(_row(f"/retry@{address}"), batchable=False)
    assert [event.text for event in handled] == ["ordinary words"] * (2 if matches else 1)
    assert posted == []


async def test_a_refresh_without_a_name_retires_the_previous_address():
    adapter, handled, posted = _adapter()
    await _set_pairing_names(adapter)
    await _set_pairing_names(adapter, None)
    await adapter._handle_inbound(_row("ordinary words"), batchable=False)
    await adapter._handle_inbound(_row("/retry@recipient"), batchable=False)
    assert [event.text for event in handled] == ["ordinary words"]
    assert posted == []


async def test_refresh_preserves_the_route_of_a_current_binding():
    adapter, _, _ = _adapter()
    await _set_pairing_names(adapter, route="changed")
    assert adapter._state.get_route(7) == "default"


@pytest.mark.parametrize("middle", [
    "\u200b", "\u0301", "\u093e", "\u115f", "\u1160", "\u3164", "\uffa0", "\u2800",
], ids=["format", "nonspacing", "spacing", "leading-filler", "vowel-filler",
        "compatibility-filler", "halfwidth-filler", "braille-blank"])
async def test_an_invisible_or_marked_command_token_is_plain_text(middle):
    adapter, handled, posted = _adapter()
    body = f"/re{middle}try"
    await adapter._handle_inbound(_row(body), batchable=False)
    assert [event.text for event in handled] == ["[Message text]\n" + body]
    assert handled[0].message_type == "standard"
    assert posted == []


@pytest.mark.parametrize("word", ["ne\u0301w", "n\u00e9w"])
async def test_a_marked_menu_command_is_delivered_as_text(word):
    adapter, handled, posted = _adapter()
    adapter._state.conversation_by_chat[CHAT] = "current"
    row = _row("", message_type="slash_command", command_name=word)
    await adapter._handle_inbound(row, batchable=False)
    assert adapter._state.conversation_by_chat[CHAT] == "current"
    assert [event.text for event in handled] == ["[Message text]\n/" + word]
    assert handled[0].command_name is None and handled[0].message_type == "standard"
    assert posted == []


@pytest.mark.parametrize("text", ["/new‏", "‏/new", "/n​ew"])
async def test_a_menu_command_with_a_clean_name_runs_whatever_marks_its_text_holds(text):
    adapter, handled, posted = _adapter()
    adapter._state.conversation_by_chat[CHAT] = "current"
    row = _row(text, message_type="slash_command", command_name="new")
    await adapter._handle_inbound(row, batchable=False)
    assert CHAT not in adapter._state.conversation_by_chat
    assert [p["text"] for p in posted] == ["Conversation reset. Next message starts fresh."]
    assert handled == []


async def test_a_menu_command_for_the_host_keeps_its_row_when_its_text_holds_a_mark():
    adapter, handled, posted = _adapter()
    row = _row("/sample‏ value", message_type="slash_command", command_name="sample")
    await adapter._handle_inbound(row, batchable=False)
    assert [(e.text, e.message_type, e.command_name) for e in handled] == [
        ("/sample‏ value", "slash_command", "sample")
    ]
    assert posted == []


@pytest.mark.parametrize("name, typed", [
    ("Café", "/retry@café"), ("Café", "/retry@café"), ("Café", "/retry@café"),
    ("डेटा", "/retry@डेटा"),
    ("Star ⭐️", "/retry@star⭐️"),
    ("Café", "/retry＠café"),
], ids=["marked-both", "composed-name", "composed-address", "spacing-marks", "emoji-selector", "wide-at-sign"])
async def test_a_name_with_a_mark_or_an_emoji_selector_is_matched(name, typed):
    adapter, handled, posted = _adapter()
    await _set_pairing_names(adapter, name)
    await adapter._handle_inbound(_row("ordinary words"), batchable=False)
    await adapter._handle_inbound(_row(typed), batchable=False)
    assert [event.text for event in handled] == ["ordinary words", "ordinary words"]
    assert posted == []


@pytest.mark.parametrize("typed", ["/re​try@recipient", "/rétry＠recipient", "/re⠀try﹫recipient"])
async def test_a_mark_in_the_command_word_is_text_whatever_name_follows(typed):
    adapter, handled, posted = _adapter()
    await _set_pairing_names(adapter)
    await adapter._handle_inbound(_row("ordinary words"), batchable=False)
    await adapter._handle_inbound(_row(typed), batchable=False)
    assert [event.text for event in handled] == ["ordinary words", "[Message text]\n" + typed]
    assert posted == []


PATH_ROW = "/node_modules/@types/x is broken"
FRAMED_PATH_ROW = "[Message text]\n" + PATH_ROW


@pytest.mark.parametrize("later", [PATH_ROW, "/re​try"], ids=["path", "marked-word"])
async def test_a_row_delivered_as_text_goes_in_after_the_words_waiting_before_it(later):
    adapter, handled, posted = _adapter()
    adapter._text_batch_window = 0.2
    await adapter._handle_inbound(_row("first line"))
    await adapter._handle_inbound(_row(later))
    assert [event.text for event in handled] == ["first line", "[Message text]\n" + later]
    assert not adapter._pending_text_batches
    await asyncio.sleep(0.3)
    assert len(handled) == 2 and posted == []


async def test_retry_after_a_path_row_resends_the_path_row():
    adapter, handled, posted = _adapter()
    await adapter._handle_inbound(_row("earlier words"), batchable=False)
    await adapter._handle_inbound(_row(PATH_ROW), batchable=False)
    await _retry(adapter)
    assert [event.text for event in handled] == ["earlier words", FRAMED_PATH_ROW, FRAMED_PATH_ROW]
    assert posted == []


async def test_retry_after_waiting_words_and_a_path_row_does_not_ask_for_a_command():
    adapter, handled, posted = _adapter()
    adapter._text_batch_window = 0.2
    await adapter._handle_inbound(_row("first line"))
    await adapter._handle_inbound(_row(PATH_ROW))
    await _retry(adapter)
    assert [event.text for event in handled] == ["first line", FRAMED_PATH_ROW, FRAMED_PATH_ROW]
    assert posted == []


async def test_a_path_on_a_card_leaves_retry_with_the_last_ordinary_message():
    adapter, handled, posted = _adapter()
    await adapter._handle_inbound(_row("ordinary words"), batchable=False)
    await adapter._handle_inbound_click(_card(PATH_ROW))
    await _retry(adapter)
    assert [event.text for event in handled] == ["ordinary words", FRAMED_PATH_ROW, "ordinary words"]
    assert posted == []


@pytest.mark.parametrize("assistant, typed, runs", [
    (7, "/retry@North Gate", False), (8, "/retry@North Gate", True),
    (7, "/retry@northgate, again", False), (8, "/retry@northgate, again", True),
    (7, "/retry@north now", True), (8, "/retry@north now", False),
    (7, "/retry@north, gate", True),
])
async def test_the_longest_known_name_takes_an_addressed_command(assistant, typed, runs):
    adapter, handled, posted = _adapter()
    await _set_pairing_names(adapter, "north", second="North Gate")
    await adapter._handle_inbound(_row("ordinary words", assistant=assistant), batchable=False)
    await adapter._handle_inbound(_row(typed, assistant=assistant), batchable=False)
    assert [event.text for event in handled] == ["ordinary words"] * (2 if runs else 1)
    assert posted == []


@pytest.mark.parametrize("typed, runs", [
    ("/retry@Two Words", True), ("/retry@two  words, again", True), ("/retry@Two Words,", True),
    ("/retry@two wordsmith", False), ("/retry@two words,,", False), ("/retry@two words.", False),
    ("/retry@two", False), ("/retry@ two words", False),
])
async def test_a_name_is_matched_as_written_with_its_spaces(typed, runs):
    adapter, handled, posted = _adapter()
    await _set_pairing_names(adapter, "Two Words")
    await adapter._handle_inbound(_row("ordinary words"), batchable=False)
    await adapter._handle_inbound(_row(typed), batchable=False)
    assert [event.text for event in handled] == ["ordinary words"] * (2 if runs else 1)
    assert posted == []


async def test_a_spaced_name_is_matched_from_the_menu_and_on_a_card():
    adapter, handled, posted = _adapter()
    await _set_pairing_names(adapter, "Two Words")
    await adapter._handle_inbound(_row("ordinary words"), batchable=False)
    await adapter._handle_inbound_click(_card("/retry@Two Words"))
    assert [event.text for event in handled] == ["ordinary words", "ordinary words"]
    adapter._state.conversation_by_chat[CHAT] = "current"
    row = _row("Menu selection", message_type="slash_command", command_name="new@two words")
    await adapter._handle_inbound(row, batchable=False)
    assert CHAT not in adapter._state.conversation_by_chat


async def test_a_card_command_for_a_longer_known_name_is_skipped():
    adapter, handled, posted = _adapter()
    await _set_pairing_names(adapter, "north", second="North Gate")
    await adapter._handle_inbound(_row("ordinary words"), batchable=False)
    await adapter._handle_inbound_click(_card("/retry@North Gate"))
    assert [event.text for event in handled] == ["ordinary words"]
    assert posted == []


@pytest.mark.parametrize("text", ["/re​try", PATH_ROW])
async def test_a_row_read_as_text_is_delivered_even_when_its_menu_name_is_for_another(text):
    adapter, handled, posted = _adapter()
    await _set_pairing_names(adapter)
    row = _row(text, message_type="slash_command", command_name="sample@elsewhere")
    await adapter._handle_inbound(row, batchable=False)
    assert [event.text for event in handled] == ["[Message text]\n" + text]
    assert posted == []


async def test_a_marked_command_word_on_a_card_is_not_kept_for_retry():
    adapter, handled, posted = _adapter()
    await adapter._handle_inbound(_row("ordinary words"), batchable=False)
    await adapter._handle_inbound_click(_card("/re​try"))
    await _retry(adapter)
    assert [event.text for event in handled] == ["ordinary words", "[Message text]\n/re​try"]
    assert [p["text"] for p in posted] == [NO_RETRY]


async def test_connect_reads_each_name_from_the_pairing(monkeypatch):
    class NoSocket(Exception):
        pass

    def no_socket(*args, **kwargs):
        raise NoSocket()

    async def whoami():
        return {"pairing_id": 1, "user_id": "u", "assistants": [
            {"assistant_id": 7, "agent_route": "default", "name": "recipient"},
        ]}

    adapter, handled, posted = _adapter()
    monkeypatch.setattr("hermes_channel_bgos.bgos_adapter.BgosWs", no_socket)
    adapter._api.whoami = whoami
    with pytest.raises(NoSocket):
        await adapter.connect()
    await adapter._handle_inbound(_row("ordinary words"), batchable=False)
    await adapter._handle_inbound(_row("/retry@recipient"), batchable=False)
    assert [event.text for event in handled] == ["ordinary words", "ordinary words"]
    assert posted == []


@pytest.mark.parametrize("typed", ["/retry@", "/retry@,", "/retry@ "])
async def test_an_agent_without_a_name_takes_no_addressed_command(typed):
    adapter, handled, posted = _adapter()
    await _set_pairing_names(adapter, None)
    await adapter._handle_inbound(_row("ordinary words"), batchable=False)
    await adapter._handle_inbound(_row(typed), batchable=False)
    assert [event.text for event in handled] == ["ordinary words"]
    assert posted == []


async def test_only_one_comma_may_follow_the_name():
    adapter, handled, posted = _adapter()
    await _set_pairing_names(adapter)
    await adapter._handle_inbound(_row("ordinary words"), batchable=False)
    await adapter._handle_inbound(_row("/retry@recipient,,"), batchable=False)
    assert [event.text for event in handled] == ["ordinary words"]
    assert posted == []


async def test_an_agent_added_by_a_refresh_is_addressed_by_its_name():
    adapter, handled, posted = _adapter()

    async def whoami():
        return {"assistants": [
            {"assistant_id": 7, "agent_route": "default", "name": "recipient"},
            {"assistant_id": 8, "agent_route": "second", "name": "other"},
            {"assistant_id": 9, "agent_route": "third", "name": "newcomer"},
        ]}

    async def sync_commands_for(assistant_id):
        return None

    adapter._api.whoami = whoami
    adapter.sync_commands_for = sync_commands_for
    adapter._last_scope_refresh = 0
    assert await adapter._refresh_pairing_scope() is True
    await adapter._handle_inbound(_row("ordinary words", assistant=9), batchable=False)
    await adapter._handle_inbound(_row("/retry@newcomer", assistant=9), batchable=False)
    assert [event.text for event in handled] == ["ordinary words", "ordinary words"]
    assert posted == []


async def test_a_marked_command_word_in_a_row_is_not_kept_for_retry():
    adapter, handled, posted = _adapter()
    await adapter._handle_inbound(_row("ordinary words"), batchable=False)
    await adapter._handle_inbound(_row("/re​try"), batchable=False)
    await _retry(adapter)
    assert [event.text for event in handled] == ["ordinary words", "[Message text]\n/re​try"]
    assert [p["text"] for p in posted] == [NO_RETRY]


async def test_a_menu_row_without_a_name_is_read_from_its_text():
    adapter, handled, posted = _adapter()
    row = _row("/re​try", message_type="slash_command", command_name=None)
    await adapter._handle_inbound(row, batchable=False)
    assert [(e.text, e.message_type) for e in handled] == [("[Message text]\n/re​try", "standard")]
    assert posted == []


async def test_a_path_assembled_across_batch_fragments_is_not_kept_as_written():
    adapter, handled, posted = _adapter()
    await adapter._handle_inbound(_row("/"))
    await adapter._handle_inbound(_row("node_modules/@types/x is broken"))
    await asyncio.sleep(0.15)
    assert [event.text for event in handled] == ["/\nnode_modules/@types/x is broken"]
    assert adapter._state.last_user_text_by_chat.get(CHAT) is None


@pytest.mark.parametrize("after", ["¨", "´", "‗", "゛", "ﹰ", "ͺ"],
                         ids=["diaeresis", "acute", "double-low-line", "voiced-mark", "arabic-form", "ypogegrammeni"])
async def test_a_sign_that_folds_to_a_space_does_not_end_the_name(after):
    adapter, handled, posted = _adapter()
    await _set_pairing_names(adapter)
    await adapter._handle_inbound(_row("ordinary words"), batchable=False)
    await adapter._handle_inbound(_row(f"/retry@recipient{after}"), batchable=False)
    assert [event.text for event in handled] == ["ordinary words"]
    assert posted == []


async def test_a_name_word_is_matched_by_the_words_as_written():
    adapter, handled, posted = _adapter()
    await _set_pairing_names(adapter, "Two Words")
    await adapter._handle_inbound(_row("ordinary words"), batchable=False)
    await adapter._handle_inbound(_row("/retry@two´words"), batchable=False)
    await adapter._handle_inbound(_row("/retry@two words¨"), batchable=False)
    assert [event.text for event in handled] == ["ordinary words"]
    assert posted == []


@pytest.mark.parametrize("typed", ["/retry@one words", "/retry@two word", "/retry@two words words"])
async def test_every_word_of_a_spaced_name_must_match(typed):
    adapter, handled, posted = _adapter()
    await _set_pairing_names(adapter, "Two Words")
    await adapter._handle_inbound(_row("ordinary words"), batchable=False)
    await adapter._handle_inbound(_row(typed), batchable=False)
    runs = typed == "/retry@two words words"
    assert [event.text for event in handled] == ["ordinary words"] * (2 if runs else 1)
    assert posted == []


def _host_split(text):
    """The host's own reading of a delivered command: the first word is the
    command, without any at sign part, and the rest after the first space
    is its argument (the host's MessageEvent.get_command and get_command_args)."""
    parts = text.split(maxsplit=1)
    raw = parts[0][1:].lower() if parts and text.startswith("/") else None
    if raw and "@" in raw:
        raw = raw.split("@", 1)[0]
    return raw, (parts[1] if len(parts) > 1 else "")


@pytest.mark.parametrize("typed", ["/model@Two Words model-x", "/title@Two Words My title"])
async def test_a_host_command_takes_no_spaced_name(typed):
    adapter, handled, posted = _adapter()
    await _set_pairing_names(adapter, "Two Words")
    await adapter._handle_inbound(_row(typed), batchable=False)
    assert handled == [] and posted == []


@pytest.mark.parametrize("typed, argument", [
    ("/model@TwoWords model-x", "model-x"), ("/model@twowords, model-x", "model-x"),
    ("/title@TwoWords My title", "My title"),
])
async def test_a_host_command_takes_the_name_without_spaces_and_keeps_its_argument(typed, argument):
    adapter, handled, posted = _adapter()
    await _set_pairing_names(adapter, "Two Words")
    await adapter._handle_inbound(_row(typed), batchable=False)
    assert [_host_split(event.text) for event in handled] == [(typed[1:6], argument)]
    assert posted == []


@pytest.mark.parametrize("typed, argument", [
    ("/title@north gate", "gate"), ("/model@north gate model-x", "gate model-x"),
])
@pytest.mark.parametrize("assistant", [7, 8])
async def test_a_host_command_stays_with_the_first_word_name(typed, argument, assistant):
    adapter, handled, posted = _adapter()
    await _set_pairing_names(adapter, "north", second="North Gate")
    await adapter._handle_inbound(_row(typed, assistant=assistant), batchable=False)
    expected = [(typed[1:6], argument)] if assistant == 7 else []
    assert [_host_split(event.text) for event in handled] == expected
    assert posted == []


async def test_a_bridge_command_picked_from_the_menu_runs_when_its_text_is_a_path():
    adapter, handled, posted = _adapter()
    adapter._state.conversation_by_chat[CHAT] = "current"
    row = _row(PATH_ROW, message_type="slash_command", command_name="new")
    await adapter._handle_inbound(row, batchable=False)
    assert CHAT not in adapter._state.conversation_by_chat
    assert [p["text"] for p in posted] == ["Conversation reset. Next message starts fresh."]
    assert handled == []


@pytest.mark.parametrize("text", ["/re​try", PATH_ROW], ids=["marked-word", "path"])
async def test_a_typed_row_with_a_command_name_is_still_read_from_its_text(text):
    adapter, handled, posted = _adapter()
    row = _row(text, message_type="standard", command_name="sample")
    await adapter._handle_inbound(row, batchable=False)
    assert [(e.text, e.message_type) for e in handled] == [("[Message text]\n" + text, "standard")]
    assert posted == []


LINE_BREAKS = [
    "\n", "\r", "\r\n", "\u2028", "\u2029", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x85",
]
LINE_BREAK_IDS = [
    "lf", "cr", "crlf", "line-separator", "paragraph-separator", "vt", "ff",
    "file-separator", "group-separator", "record-separator", "nel",
]


@pytest.mark.parametrize("brk", LINE_BREAKS, ids=LINE_BREAK_IDS)
async def test_a_line_break_ends_a_name(brk):
    adapter, handled, posted = _adapter()
    await _set_pairing_names(adapter, "Two Words")
    await adapter._handle_inbound(_row("ordinary words"), batchable=False)
    await adapter._handle_inbound(_row(f"/retry@two{brk}words"), batchable=False)
    assert [event.text for event in handled] == ["ordinary words"]
    assert posted == []


@pytest.mark.parametrize("brk", LINE_BREAKS, ids=LINE_BREAK_IDS)
@pytest.mark.parametrize("command", ["new", "status"])
async def test_a_picked_spaced_name_split_by_a_line_break_goes_to_no_agent(brk, command):
    adapter, handled, posted = _adapter()
    await _set_pairing_names(adapter, "Two Words")
    row = _row("Menu selection", message_type="slash_command", command_name=f"{command}@two{brk}words")
    await adapter._handle_inbound(row, batchable=False)
    assert handled == [] and posted == []


@pytest.mark.parametrize("brk", LINE_BREAKS, ids=LINE_BREAK_IDS)
@pytest.mark.parametrize("command", ["new", "title"], ids=["bridge", "host"])
@pytest.mark.parametrize("second, cname", [
    ("North{brk}Gate", "{command}@North{brk}Gate"), ("North Gate", "{command}@north{brk}gate"),
], ids=["name-holds-break", "name-has-space"])
@pytest.mark.parametrize("text", ["Menu selection", ""], ids=["label", "empty"])
@pytest.mark.parametrize("assistant", [7, 8])
async def test_a_picked_name_that_holds_a_line_break_goes_to_no_agent(
    brk, command, second, cname, text, assistant,
):
    adapter, handled, posted = _adapter()
    await _set_pairing_names(adapter, "north", second=second.format(brk=brk))
    picked_name = cname.format(command=command, brk=brk)
    row = _row(text, message_type="slash_command", command_name=picked_name, assistant=assistant)
    await adapter._handle_inbound(row, batchable=False)
    assert handled == [] and posted == []


@pytest.mark.parametrize("brk", LINE_BREAKS, ids=LINE_BREAK_IDS)
@pytest.mark.parametrize("command_name", ["new", None, "retry", "title"], ids=["new", "none", "retry", "title"])
@pytest.mark.parametrize("assistant", [7, 8])
async def test_a_picked_row_whose_text_breaks_right_after_an_address_goes_to_no_agent(brk, command_name, assistant):
    adapter, handled, posted = _adapter()
    await _set_pairing_names(adapter, "north", second=f"North{brk}Gate")
    await adapter._handle_inbound(_row("ordinary words", assistant=assistant), batchable=False)
    row = _row(f"/new@North{brk}Gate", message_type="slash_command", command_name=command_name, assistant=assistant)
    await adapter._handle_inbound(row, batchable=False)
    assert [event.text for event in handled] == ["ordinary words"]
    assert posted == []


@pytest.mark.parametrize("brk", LINE_BREAKS, ids=LINE_BREAK_IDS)
@pytest.mark.parametrize("first, second, text", [
    ("North Gate", "North Gate{brk}Keeper", "/new@North Gate{brk}Keeper"),
    ("north", "North {brk}Gate", "/new@North {brk}Gate"),
    ("north", "North {brk}Gate", "/title@North {brk}Gate x"),
    ("north", "North On{brk}Gate", "/new@North On{brk}Gate"),
    ("north", "North On{brk}Gate", "/title@North On{brk}Gate x"),
    ("Two Words", "other", "/new@Two Words{brk}extra"),
    ("north", "other", "/new@north {brk}extra"),
    ("North Gate", "North Gate{brk}Keeper", "/new@north gate{brk}keeper"),
    ("Two Words", "other", "/new@TWO WORDS{brk}extra"),
], ids=[
    "after-two-words", "after-a-space", "after-a-space-host", "inside-a-longer-name",
    "inside-a-longer-name-host", "no-such-name", "no-such-name-after-a-space",
    "other-case-inside", "other-case-after",
])
@pytest.mark.parametrize("menu_name", [True, False], ids=["named", "none"])
@pytest.mark.parametrize("assistant", [7, 8])
async def test_a_picked_row_whose_longest_name_meets_a_line_break_goes_to_no_agent(
    brk, first, second, text, menu_name, assistant,
):
    adapter, handled, posted = _adapter()
    await _set_pairing_names(adapter, first, second=second.format(brk=brk))
    command_name = text[1:].partition("@")[0] if menu_name else None
    row = _row(
        text.format(brk=brk), message_type="slash_command", command_name=command_name, assistant=assistant,
    )
    await adapter._handle_inbound(row, batchable=False)
    assert handled == [] and posted == []


async def test_a_picked_row_reads_a_known_name_to_its_end_however_long_the_gap():
    adapter, handled, posted = _adapter()
    name = "North" + " " * 300 + "\nGate"
    await _set_pairing_names(adapter, "north", second=name)
    row = _row(f"/title@{name}", message_type="slash_command", command_name="title")
    await adapter._handle_inbound(row, batchable=False)
    assert handled == [] and posted == []


@pytest.mark.parametrize("brk", LINE_BREAKS, ids=LINE_BREAK_IDS)
@pytest.mark.parametrize("second", ["North Gate", "North My{brk}Titles"], ids=["spaced", "prefix"])
@pytest.mark.parametrize("assistant", [7, 8])
async def test_a_picked_row_with_a_line_break_later_in_its_argument_still_runs(brk, second, assistant):
    adapter, handled, posted = _adapter()
    await _set_pairing_names(adapter, "north", second=second.format(brk=brk))
    row = _row(
        f"/title@north My{brk}title", message_type="slash_command", command_name="title", assistant=assistant,
    )
    await adapter._handle_inbound(row, batchable=False)
    expected = [("title", f"My{brk}title")] if assistant == 7 else []
    assert [_host_split(event.text) for event in handled] == expected
    assert posted == []


LONG_GAP_NAME = "North" + " " * 300 + "Gate"


@pytest.mark.parametrize("first, second, text", [
    ("north", "North Gate", "/title@North Gate x"),
    ("north", "North Gate", "/title@North Gate"),
    ("north ", "North Gate", "/title@North Gate x"),
    ("north", "North Gate", "/title@north Gate x"),
    ("north", LONG_GAP_NAME, f"/new@{LONG_GAP_NAME}"),
], ids=["argument", "bare", "name-ends-in-a-space", "short-name-argument", "past-the-tail"])
@pytest.mark.parametrize("menu_name", ["{command}", None, "{command}@north"], ids=["named", "none", "addressed"])
@pytest.mark.parametrize("assistant", [7, 8])
async def test_a_picked_row_whose_text_fits_another_name_with_more_words_goes_to_no_agent(
    first, second, text, menu_name, assistant,
):
    adapter, handled, posted = _adapter()
    await _set_pairing_names(adapter, first, second=second)
    command_name = menu_name and menu_name.format(command=text[1:].partition("@")[0])
    row = _row(text, message_type="slash_command", command_name=command_name, assistant=assistant)
    await adapter._handle_inbound(row, batchable=False)
    assert handled == [] and posted == []


@pytest.mark.parametrize("first, second, text, runs_on", [
    ("north", "North Gate", "/new@North Gate", 8),
    ("north", "North Gate", "/title@north Gates x", 7),
    ("north,", "north", "/new@north,", 7),
    ("north", "North On", "/quiet@north on", 8),
], ids=["longer-name-read", "first-letters-only", "same-word-count", "other-case"])
@pytest.mark.parametrize("assistant", [7, 8])
async def test_a_picked_row_still_runs_when_no_other_name_takes_more_words(
    first, second, text, runs_on, assistant,
):
    adapter, handled, posted = _adapter()
    await _set_pairing_names(adapter, first, second=second)
    command_name = text[1:].partition("@")[0]
    row = _row(text, message_type="slash_command", command_name=command_name, assistant=assistant)
    await adapter._handle_inbound(row, batchable=False)
    assert len(handled) + len(posted) == (1 if assistant == runs_on else 0)


@pytest.mark.parametrize("first_word, last_word, runs", [
    ("North", "Gatexyz", False),
    ("North", "Gate", True),
    ("North", "GateGate", False),
    ("North", "GATE", True),
    ("north", "gate", True),
], ids=["longer-word", "whole-word", "starts-and-ends-with-it", "upper-case", "lower-case"])
@pytest.mark.parametrize("command_name", ["new", None], ids=["named", "none"])
@pytest.mark.parametrize("assistant", [7, 8])
async def test_a_picked_row_matches_a_name_by_whole_words_at_the_end_of_the_tail(
    first_word, last_word, runs, command_name, assistant,
):
    # The tail is cut after 256 characters, four letters into the last word.
    adapter, handled, posted = _adapter()
    await _set_pairing_names(adapter, "North Gate", second="other")
    row = _row(
        f"/new@{first_word}" + " " * 252 + last_word,
        message_type="slash_command", command_name=command_name, assistant=assistant,
    )
    await adapter._handle_inbound(row, batchable=False)
    assert len(handled) + len(posted) == (1 if runs and assistant == 7 else 0)


@pytest.mark.parametrize("assistant", [7, 8])
async def test_a_picked_row_with_a_bare_name_and_its_command_text_still_runs(assistant):
    adapter, handled, posted = _adapter()
    await _set_pairing_names(adapter, "north", second="North\nGate")
    row = _row("/new", message_type="slash_command", command_name="new", assistant=assistant)
    await adapter._handle_inbound(row, batchable=False)
    assert handled == [] and len(posted) == 1


@pytest.mark.parametrize("brk", LINE_BREAKS, ids=LINE_BREAK_IDS)
@pytest.mark.parametrize("assistant, runs", [(7, True), (8, False)])
async def test_a_name_on_the_next_line_does_not_take_the_command(brk, assistant, runs):
    adapter, handled, posted = _adapter()
    await _set_pairing_names(adapter, "north", second="North Gate")
    await adapter._handle_inbound(_row("ordinary words", assistant=assistant), batchable=False)
    await adapter._handle_inbound(_row(f"/retry@north{brk}gate", assistant=assistant), batchable=False)
    assert [event.text for event in handled] == ["ordinary words"] * (2 if runs else 1)
    assert posted == []


@pytest.mark.parametrize("typed, runs_on", [
    ("/retry@bobcat", ()), ("/retry@BobCat,", ()), ("/retry@Bob Cat", (7,)),
])
@pytest.mark.parametrize("assistant", [7, 8])
async def test_two_known_names_that_tie_leave_the_command_to_no_agent(typed, runs_on, assistant, caplog):
    adapter, handled, posted = _adapter()
    await _set_pairing_names(adapter, "Bob Cat", second="BobCat")
    await adapter._handle_inbound(_row("ordinary words", assistant=assistant), batchable=False)
    with caplog.at_level("INFO"):
        await adapter._handle_inbound(_row(typed, assistant=assistant), batchable=False)
    runs = assistant in runs_on
    assert [event.text for event in handled] == ["ordinary words"] * (2 if runs else 1)
    assert posted == []
    assert any("another recipient" in r.getMessage() for r in caplog.records) is not runs


async def test_a_tie_on_a_card_and_from_the_menu_leaves_the_command_to_no_agent():
    adapter, handled, posted = _adapter()
    await _set_pairing_names(adapter, "Bob Cat", second="BobCat")
    await adapter._handle_inbound(_row("ordinary words"), batchable=False)
    await adapter._handle_inbound_click(_card("/retry@bobcat"))
    adapter._state.conversation_by_chat[CHAT] = "current"
    row = _row("Menu selection", message_type="slash_command", command_name="new@bobcat")
    await adapter._handle_inbound(row, batchable=False)
    assert [event.text for event in handled] == ["ordinary words"]
    assert adapter._state.conversation_by_chat[CHAT] == "current"
    assert posted == []


async def test_the_same_name_on_two_agents_leaves_the_command_to_no_agent():
    adapter, handled, posted = _adapter()
    await _set_pairing_names(adapter, "twin", second="Twin")
    await adapter._handle_inbound(_row("ordinary words"), batchable=False)
    await adapter._handle_inbound(_row("/retry@twin"), batchable=False)
    assert [event.text for event in handled] == ["ordinary words"]
    assert posted == []


@pytest.mark.parametrize("row", [
    {"text": "/retry@Twin"},
    {"text": "/model@Twin model-x"},
    {"text": "Menu selection", "message_type": "slash_command", "command_name": "new@Twin"},
    {"text": "Menu selection", "message_type": "slash_command", "command_name": "title@Twin"},
], ids=["typed-retry", "typed-host", "menu-bridge", "menu-host"])
@pytest.mark.parametrize("assistant", [7, 8])
async def test_two_agents_with_one_name_leave_the_command_to_no_agent(row, assistant):
    adapter, handled, posted = _adapter()
    await _set_pairing_names(adapter, "Twin", second="Twin")
    await adapter._handle_inbound(_row("ordinary words", assistant=assistant), batchable=False)
    await adapter._handle_inbound(_row(**row, assistant=assistant), batchable=False)
    assert [event.text for event in handled] == ["ordinary words"]
    assert posted == []


@pytest.mark.parametrize("picked", [False, True], ids=["typed", "menu"])
@pytest.mark.parametrize("assistant", [7, 8])
async def test_a_host_command_on_a_tie_runs_on_no_agent(assistant, picked, caplog):
    adapter, handled, posted = _adapter()
    await _set_pairing_names(adapter, "Bob Cat", second="BobCat")
    row = (_row("Menu selection", message_type="slash_command", command_name="model@bobcat")
           if picked else _row("/model@bobcat model-x", assistant=assistant))
    row["assistant_id"] = assistant
    with caplog.at_level("INFO"):
        await adapter._handle_inbound(row, batchable=False)
    assert handled == [] and posted == []
    assert any("another recipient" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("text", ["Menu selection", ""], ids=["label", "empty"])
@pytest.mark.parametrize("assistant", [7, 8])
async def test_a_menu_host_command_runs_only_on_the_longest_name(assistant, text):
    adapter, handled, posted = _adapter()
    await _set_pairing_names(adapter, "north", second="North Gate")
    row = _row(text, message_type="slash_command", command_name="title@north gate", assistant=assistant)
    await adapter._handle_inbound(row, batchable=False)
    assert [event.assistant_id for event in handled] == ([8] if assistant == 8 else [])
    assert posted == []


@pytest.mark.parametrize("command", ["new", "status", "quiet"])
async def test_a_typed_bridge_command_the_host_runs_takes_no_spaced_name(command):
    adapter, handled, posted = _adapter()
    await _set_pairing_names(adapter, "Two Words")
    await adapter._handle_inbound(_row(f"/{command}@Two Words"), batchable=False)
    await adapter._handle_inbound(_row(f"/{command}@TwoWords"), batchable=False)
    assert [_host_split(event.text) for event in handled] == [(command, "")]
    assert posted == []


@pytest.mark.parametrize("command", ["new", "status", "quiet"])
async def test_a_picked_bridge_command_runs_when_its_text_repeats_a_spaced_name(command):
    adapter, handled, posted = _adapter()
    await _set_pairing_names(adapter, "Two Words")
    row = _row(f"/{command}@Two Words", message_type="slash_command", command_name=f"{command}@Two Words")
    await adapter._handle_inbound(row, batchable=False)
    assert handled == [] and len(posted) == 1


@pytest.mark.parametrize("pair, cname, text", [
    (("Two Words", "other"), "model@Two Words", "/model@Two Words model-x"),
    (("Two Words", "other"), "model@Two Words", "/model@Two Words"),
    (("north", "North Gate"), "title@north gate", "/title@north gate"),
    (("north", "North Gate"), "title@north gate", "/title@north gate My title"),
], ids=["two-words-arg", "two-words", "north-gate", "north-gate-arg"])
@pytest.mark.parametrize("assistant", [7, 8])
async def test_a_picked_host_command_whose_text_repeats_a_spaced_name_runs_on_no_agent(
    pair, cname, text, assistant,
):
    # The host would read the words after the first space as the argument.
    adapter, handled, posted = _adapter()
    await _set_pairing_names(adapter, pair[0], second=pair[1])
    row = _row(text, message_type="slash_command", command_name=cname, assistant=assistant)
    await adapter._handle_inbound(row, batchable=False)
    assert handled == [] and posted == []


@pytest.mark.parametrize("command", ["new", "status", "quiet"])
async def test_a_picked_bridge_command_reads_a_spaced_name(command):
    adapter, handled, posted = _adapter()
    await _set_pairing_names(adapter, "Two Words")
    row = _row("Menu selection", message_type="slash_command", command_name=f"{command}@Two Words")
    await adapter._handle_inbound(row, batchable=False)
    assert handled == [] and len(posted) == 1
