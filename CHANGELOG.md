# Changelog

Older releases are described in the README sections named after their version.

## 0.32.7 (unreleased)

- A message sent while a gateway update question waits is kept and answered later. Before, a message from anyone but the pairing owner was dropped until the question was gone (up to 30 minutes). Now it is held and handed to the agent once, in order, after the question is answered, declined or times out. Each waits for the turn before it to end, so none cuts another one short. If the next question opens first, the rest waits for that one too.
- A held message is never the answer, whoever wrote it. Only the owner's typed message, and the owner's tap or custom text on the question's own card, answer it. A file, a `/retry`, or a tap on another card is held, also from the owner.
- What the owner writes right after an answer is kept as well. Before, it was lost when Hermes had not read the answer yet.
- A held `/approve` or `/deny` reaches the agent as words, so it cannot approve a command that asks later. Other held commands run when they are handed over. Once the question is gone, new commands and replies to a question of the running turn go in at once.
- Only the session that was asked waits. Other chats, and other agents with a session of their own, go on. `/new`, `/status` and `/quiet` are still answered at once.
- On a restart a held message is not lost. It is not acknowledged: its agent's cursor is not moved for it and its id is kept in `bgos_pending_unknown.json`, so the next process fetches it again. That record lasts one hour and 50 records are kept. A held tap is push only, so it is kept in `bgos_held_taps.json` until it is handed over.
- At most 25 messages and taps wait per session. A newer one past that is dropped and logged as a warning.

## 0.32.6 (unreleased)

- Federated rows stay separate from local messages. Unnumbered text with an invisible prefix can no longer imitate a message header.
- Only the pairing owner can answer a pending gateway update. Yes and No buttons send the same answers as typing `y` and `n`.
- The guide explains button replies without a card ID and custom text delivered only on the click.

## 0.32.5 (unreleased)

- Incoming chat messages show their BGOS ID on line one. A batch from one sender uses `[bgos message_id=N earlier=A,B]` with the newest ID first. Lookalikes in the body stay ordinary text.
- Commands, text starting with `/` and pending `/update` replies stay plain. Button replies identify the answered card separately, and blank taps start no turn.

## 0.32.4 (unreleased)

- HOAI scheduled wakes now reach Hermes 1.0 as unattended turns, so its default approvals block risky writes such as merging a pull request or pushing to main.

## 0.32.3 (unreleased)

Another agent's tag in a group reaches a Hermes agent, and a deleted agent's route is dropped at once.

- Skills reports now include a source when it is known: installed from hub or bundled records; made only from a background review creation event (`action=created`, `provenance=agent_created`); or taught after the pairing owner's human-confirmed teach approval for the same chat and assistant. Clicks without `humanPrincipal: true` cannot mark a skill taught. Unknown sources stay unmarked. Existing provenance stays unchanged.
- An agent's `@Name` of another agent seated in a group or a channel wakes that agent. The backend hands the row over marked `senderType: 'room_agent'` with the author's `senderAssistantId`, and serves it only to a daemon that reads the marker, because one that does not would take it as its owner speaking. The adapter now reads it from the live push and the poll alike: the event carries `sender_type` and `sender_assistant_id`, the text always says another agent wrote it and not a person (the server's framing line, or the adapter's own when that line is missing), the row is never a bridge-local command, never batched with a person's words and never cached for `/retry`, the agent's own row is dropped (and so is one whose `senderAssistantId` is missing or unreadable, since it cannot be told apart from the agent's own; both are dropped before they could re-arm the boards and peer loop guards), and the first real reply answers the tag with `reply_to_id` set to its message. A tool progress card or a suppressed tool dump never uses that anchor up; a person writing or tapping a button in the chat first drops it, and it lapses after 30 minutes, so a later unrelated post never quotes the tag.
- The WebSocket `assistant_unbound` event (an agent deleted or unbound while the pairing still serves others) now drops that agent's route and leaves its room at once, instead of keeping a dead route until the next restart. An event for another pairing is ignored.
- A reply in a group or a channel now names the agent the row was addressed to. Before, it named the chat row's assistant, which for a group is its carrier (the creator's first agent), so `/send-message` refused the reply or posted it as that agent. A tag no longer overtakes a person's words still waiting in the text batch (those words go in first and an answer to them never quotes the tag; the tag is held behind that turn and, once released, its own answer quotes it; a tag that goes in at once after a person's words or turn, which happens only without the gateway's session tracking, answers without a quote), and an `agent_error` card leaves the tag's anchor for the real reply.
- Another agent's tag never cuts into a person's running turn. While a turn runs in the tagged agent's session, the adapter holds the tag and hands it over as a normal message once that turn ends, oldest first, each tag in a turn of its own; a person's words still waiting in the text batch, or still being taken by the gateway, go first. At most 10 tags wait for one session: a tag past that is dropped and logged, and so is a held tag whose agent left the pairing meanwhile. Its answer quotes the tag, as for a tag that found the session free, and a tag that waits never changes what the running turn's answer quotes. A normal message to a busy session would interrupt its turn, and an internal event queued behind it did not run until `hermes pause` or a drain. A person's message still interrupts as before. With nothing running, a tag goes in at once. While Hermes is paused or draining a tag is dropped, also one still held when its turn ends, as Hermes drops its own synthetic turns then. When the adapter stops, the tags it holds are dropped and logged: the agent's cursor has moved past them, so they are not answered after the restart. The hold needs the gateway's session tracking; without it a tag goes in at once. Still open: the hold looks only at the gateway's active session, the text batch and a message being taken, so a tag can still end a person's follow up turn that the gateway's own runner starts on its own path; and `/stop` does not clear held tags, they go in as normal messages after the stopped turn ends.
- Two agents of one pairing seated in the same group: each reply posts as the agent whose turn wrote it. That holds for a turn the gateway starts itself too (a heartbeat, a wake), which speaks as the agent whose Hermes profile it runs in, and an agent's `STATUS:` line is set on that agent, not on the pairing's first. Before, every reply in that chat named whichever agent's row arrived last, so one agent's answer could post as the other. The tag a reply answers, whether a person's turn is still running, and what a turn keeps while it streams (its edit throttle, its tool progress card, quiet mode's held output, the last message a peer call anchors on) are now kept per agent in a chat, so two agents working in one group at once no longer overwrite each other's edits, share one tool card or cancel each other's quiet output. On Hermes v0.23.0 the adapter computes the session key with the gateway's own per-profile method, so the running turn of an agent on a second profile is seen (the key built without the profile never matched it).
- An agent's row with no text and no file never wakes the agent. The server frames an empty body as well, so the text was never empty: the adapter now reads the body inside the framing, also when the poll could not read the room and the framing names no writer. The poll can hand an agent's row over before its text arrives: that read is passed over without remembering the row as dispatched, so the backend's push of the settled text, under the same id, still wakes the agent. Known limit: when the poll reads the row more than 5 seconds after it was written, the backend counts that read as the delivery and sends no push, so the agent does not answer it. The fix belongs to the backend, whose poll should wait for an agent's row to settle as its push does.
- Released as 0.32.3, not 0.33.0: the backend reads Hermes 0.33.0 and later as posting work notes itself, and this release does not.

## 0.32.2 (2026-11-09)

Approval buttons work again on new Hermes, and a stale card can never approve the next request.

- hermes-agent v0.22.6 (PR #87554) calls `send_exec_approval` with `request_id=...`; the hook raised TypeError and the gateway fell back to the plain text `/approve` prompt. It now accepts `request_id` and `**kwargs`. It also answers `supports_exec_approval_buttons()` with true: since v0.21.6 the runner hands an approval only to an adapter that says it renders buttons (the base answer looks for an override of `_send_exec_approval_prompt`, which this adapter does not need).
- The card keeps its request id next to the approval id, and a tap resolves only that request: `tools.approval.resolve_gateway_approval_card` on v0.23.0 and later, `resolve_gateway_approval(..., request_id=...)` on v0.22.6 and v0.22.7, first in first out on an older Hermes that sends no id. A tap on a card whose request already settled (timed out, answered with a typed `/approve`) approves nothing and edits the bubble to "Approval expired"; a repeated tap on an answered card keeps its answer.
- When the running Hermes has `tools.approval.observe_gateway_settle` (not on the published plugin API list, so optional) the stored card is dropped as soon as its request settles any other way, so `/status` stops counting it.
- The card is stored as one record (session, request id, BGOS message id) and a tap reads it with one pop. Before, a settle on Hermes' agent thread between two pops could leave the tap without its request id, and it fell back to first in first out and approved the next pending request. Once the running Hermes resolves by request id, a card never takes the first in first out path.
- Card ids restart at 1 in every adapter instance (a gateway restart, an adapter rebuilt on reconnect), so a tap must also come from the BGOS message the card was posted as. A tap on an older card that reuses the id approves nothing, answers "Approval expired", and leaves the newer card working.

## 0.32.1 (2026-10-19)

Safe media fetch, a working /reload-mcp confirm, and backoff on a revoked pairing.

- Remote media (an http or https link an agent emits for `send_image`, `send_animation` or a `MEDIA:` marker) is fetched through Hermes's public `tools.url_safety` helpers (hermes-agent v0.21.7 and later). The URL and every redirect target must be a public address (loopback, private, link local and cloud metadata addresses are refused), redirects are followed by hand up to 5 hops, and the body is streamed and cut off at 25 MiB (a declared larger length is refused before reading). If the helpers cannot be imported, remote fetches are refused (fail closed); local and `file://` paths are unchanged and keep their 100 MiB cap and sensitive path check.
- The Approve and Cancel buttons on the `/reload-mcp` prompt did nothing: the adapter imported `gateway.slash_confirm` (which does not exist) and called the resolver without `await`. It now imports `tools.slash_confirm.resolve` and awaits it.
- A revoked pairing no longer keeps polling. The backend answers a revoked token with a plain 401, so the adapter counts consecutive 401s across every authenticated call (30 in a row over at least 60 seconds, as in the Claude Code plugin). It then logs one line, stops the 5 second poll, and sends one probe every 5 minutes; the first answer that is not a refusal resumes polling and sends a heartbeat. A single 401 followed by a good answer never pauses. The 6 hour heartbeat feeds the same count and is skipped while paused. The WebSocket `pairing_revoked` event pauses at once.

## 0.32.0 (2026-10-15)

Per agent poll cursors (Channels and Organizations phase 0, PR 0.3e).

- The inbound cursor is now one per agent (assistant id) in `$HERMES_HOME/bgos_last_ids.json`, not one per gateway. A channel message addressed to two agents on one gateway reaches both: before, the first agent's row moved the shared cursor past the id and was the only one the duplicate guard let through, so the second agent lost it (in the same poll, or after a restart between the two turns).
- The poll starts from the lowest known agent cursor and keeps each row only past its own agent's cursor; the duplicate guard is per (agent, message); an idle agent is carried up to what the poll covered so it cannot pin the window.
- Migration: the old single `bgos_last_id` seeds every agent known at the first poll, so nothing is replayed and nothing is skipped. An agent exposed later starts at the newest consumed id. The old file is left in place and no longer written.
- A WS reconnect backfills from the lowest agent cursor.
- Live WS pushes batch text per (chat, agent), so the two events of a message addressed to two agents are not merged into one dispatch.
- An agent removed from the pairing and exposed again while the gateway runs rejoins at the newest consumed id instead of replaying what arrived while it was away.
- A message dropped because its assistant is not known yet is kept in memory (200 messages, one hour) and delivered once the agent is exposed; each poll asks the pairing again while one waits. Its id is also persisted in `$HERMES_HOME/bgos_pending_unknown.json` (50 live records held one hour; an expired one is remembered for a day so the same row does not start a new hour): the poll window reaches back to it, an agent bound later starts below it and the idle carry stops below it, so a restart before the agent is bound fetches the row again instead of losing it. The memory copy now lasts as long as the record (one hour), and while this process holds a row the poll window is not anchored at it. Held rows do not count toward `BGOS_BACKFILL_STORM_LIMIT`, and a record is released when its row is consumed.

## 0.31.0 (2026-10-11)

App control and the Work Stream for Hermes agents (board row 019fc652-952b).

- New `[[BGOS_UI]]action[ | target][[/BGOS_UI]]` marker: during a live HOAI voice call, POSTs one whitelisted in-call UI action to `/api/v1/integrations/voice-sessions/:sessionId/ui-action` (pairing auth). The session id is learned from the backend's consult and dispatch frames for the chat. At most 3 per reply.
- New `[[BGOS_TASK]]{"taskId","result","failed"}[[/BGOS_TASK]]` marker: POSTs the voice task result to `/api/v1/integrations/voice-tasks/:taskId/result`, the body `complete_voice_task` sends. The dispatch runner skips its automatic report for a task the marker settled.
- Both markers run on the final text, whether it arrives as a send() or as a streamed reply's finalize edit, and each block runs once per chat within 120 seconds even when a preview send and the final edit both carry it. Interim streaming edits only hide them (including a block still streaming); the standalone send path only strips complete blocks. Blocks inside fenced or inline code are documentation and never run. Malformed blocks are logged and not executed.
- A voice session learned from a frame is forgotten after 3 hours.
- The `[voice dispatch]` turn now tells the agent how to mark a task failed.
- The bundled fallback platform hint documents both markers.
