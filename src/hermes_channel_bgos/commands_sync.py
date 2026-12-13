"""Slash-command manifest construction + native-command discovery.

The manifest BGOS stores for a given assistant is the merge of:
- Hermes's native slash commands (from `hermes_cli.commands` or equivalent —
  the exact discovery API is resolved at runtime; this module falls back to
  an empty list when Hermes isn't installed).
- Four curated bridge-locals handled adapter-side: `/new`, `/retry`,
  `/status`, `/quiet`. See the design spec §4 for the policy.

Collision resolution: if Hermes defines a command with the same name as a
bridge-local (most likely `/status`), the bridge-local wins. The adapter is
the only layer with full-stack health visibility (BGOS + pairing + Hermes),
so its `/status` is more useful than Hermes's.
"""
from __future__ import annotations

import re
import unicodedata
from typing import Iterable, Literal, NamedTuple

BRIDGE_LOCAL_COMMANDS: dict[str, str] = {
    "new": "Start a fresh conversation in this chat (bridge).",
    "retry": "Resend the last ordinary message (bridge).",
    "status": "Show adapter + Hermes health (bridge).",
    "quiet": "Show or change how much behind-the-scenes work shows in this chat",
}

_WORD = r"[a-z0-9_]+(?:[-:][a-z0-9_]+)*"
_COMMAND_TOKEN = re.compile(r"^\s*[/\\]+(\S+)")
_TARGET = re.compile(_WORD, re.ASCII)
# The at sign and the two characters that fold to it.
_AT_SIGN = re.compile("[@\uff20\ufe6b]")
_TAIL_LIMIT = 256
# The commands the adapter runs itself, by lane. A typed or card command
# reaches the host unless it is a retry; one picked from the menu does not.
_RUN_HERE_PICKED = frozenset(BRIDGE_LOCAL_COMMANDS)
_RUN_HERE_TYPED = frozenset({"retry"})
_BLANK_CHARACTERS = frozenset("\u115f\u1160\u3164\uffa0\u2800")
_MARK_CATEGORIES = {"Mn", "Mc", "Me"}
_TEXT_CATEGORIES = _MARK_CATEGORIES | {"Cf"}
_DESCRIPTION_LIMIT = 100
_PROTECTED_COMMANDS = {"model", "effort", "reasoning", "think", "thinking", "provider", "t", "fast"}


class CommandWord(NamedTuple):
    """How a first word is read.

    local: a command for this agent, or no command when the name is empty.
    other: a command addressed to another recipient.
    text: a command word that holds marks, delivered as written.
    path: a path, an ordinary message that only starts with a slash.
    """

    name: str = ""
    handling: Literal["local", "text", "path", "other"] = "local"


def _fold(value: str) -> str:
    return unicodedata.normalize("NFKC", value).casefold()


def _folded_words(value: str, limit: int | None = None) -> list[str]:
    """Split where the text as written has spaces, then fold each word.

    A sign that folds to a space and a mark stays inside its word.
    """
    parts = value.split() if limit is None else value.split(maxsplit=limit)[:limit]
    return ["".join(_fold(part).split()) for part in parts]


def _name_words(name: str | None) -> list[str]:
    return [w for w in _folded_words(name) if w] if isinstance(name, str) else []


def _words_taken(rest: str, name: str | None) -> int:
    """Count the words of `rest` that a name standing at its start takes.

    The whole name must be there, word for word or with its spaces removed,
    and one comma may follow it. Zero means it is not: a name never matches
    by its first letters alone.
    """
    words = _name_words(name)
    if not words or not rest or rest[0].isspace():
        return 0
    typed = _folded_words(rest, len(words))

    def ends(word: str, wanted: str) -> bool:
        return word in (wanted, wanted + ",")

    if ends(typed[0], "".join(words)):
        return 1
    if (
        len(words) > 1
        and typed[:-1] == words[:-1]
        and ends(typed[-1], words[-1])
    ):
        return len(words)
    return 0


def _name_length(rest: str, name: str | None) -> int:
    """Measure a name standing at the start of `rest`, without its spaces."""
    return len("".join(_name_words(name))) if _words_taken(rest, name) else 0


def _name_meets_line_break(rest: str, names: Iterable[str | None]) -> bool:
    """Whether the longest of `names` standing at the start of `rest` holds a
    line break, or has one after it with only blank space between."""
    taken = max((_words_taken(rest, name) for name in names), default=0)
    if not taken:
        return False
    parts = rest.split(maxsplit=taken)
    after_name = len(parts[taken]) if len(parts) > taken else 0
    # The "x" makes a line break at the very end count as one too.
    return len((rest[:len(rest) - after_name] + "x").splitlines()) > 1


def parse_command_word(
    word: str | None, recipient: str | None = None, names: Iterable[str] = (),
) -> CommandWord:
    """Read a command name. `names` are the other agents' names."""
    return _parse(word, recipient, names, "", _RUN_HERE_PICKED)


def _parse(
    word: str | None, recipient: str | None, names: Iterable[str], tail: str,
    run_here: frozenset[str],
) -> CommandWord:
    if not isinstance(word, str) or not word:
        return CommandWord()
    # Only the command word is tested, as written: a name may hold marks.
    written = _AT_SIGN.split(word, maxsplit=1)[0]
    if not written.isascii() and any(
        ch in _BLANK_CHARACTERS or unicodedata.category(ch) in _TEXT_CATEGORIES
        for ch in written
    ):
        return CommandWord(handling="text")
    name, separator, address = _fold(word).strip().lstrip("/\\").partition("@")
    # A composed letter and its marked spelling both remain ordinary text.
    if not name.isascii() and any(
        unicodedata.category(ch) in _MARK_CATEGORIES for ch in unicodedata.normalize("NFD", name)
    ):
        return CommandWord(handling="text")
    if separator:
        # A path may hold an at sign: a command word never has a slash after it.
        if not _TARGET.fullmatch(name) or "/" in address or "\\" in address:
            return CommandWord(handling="path")
        # Names are read as written. The host takes everything after the
        # first space as a command's argument, so only a command the adapter
        # runs itself, which takes none, reads a typed name past the first
        # word. A name picked from the menu holds its spaces already. The
        # longest known name that stands there takes the command, and when
        # another agent's name fits as well, no agent takes it.
        here = name in run_here
        rest = _AT_SIGN.split(word.strip(), maxsplit=1)[1] + (tail if here else "")
        # A typed name already ends at its line. A picked name that holds a
        # line break may belong to an agent whose name holds one, so no
        # agent takes it.
        if len(rest.splitlines()) > 1:
            return CommandWord(f"{name}@{address}", "other")
        mine = _name_length(rest, recipient)
        if not mine or any(_name_length(rest, known) >= mine for known in names):
            return CommandWord(f"{name}@{address}", "other")
    return CommandWord(name)


def command_name_of(word: str | None, recipient: str | None = None) -> str:
    return parse_command_word(word, recipient).name


def may_be_command(
    text: str | None,
    message_type: str | None = None,
    command_name: str | None = None,
) -> bool:
    """Recognize picked commands and typed command words before caching a row."""
    if isinstance(command_name, str) and command_name.strip():
        return True
    if message_type == "slash_command":
        return True
    parsed = parse_typed_command(text)
    return bool(parsed.name) or parsed.handling != "local"


def parse_typed_command(
    text: str | None, recipient: str | None = None, names: Iterable[str] = (),
    picked: bool = False,
) -> CommandWord:
    """Read the command a message's text starts with. `picked` is set for a
    row picked from the menu, whose bridge commands the adapter runs itself."""
    match = _COMMAND_TOKEN.match(text) if isinstance(text, str) else None
    if not match:
        return CommandWord()
    # A name never runs on past its line, whatever line break ends it.
    after = text[match.end():match.end() + _TAIL_LIMIT]
    tail = (after.splitlines() or [""])[0]
    run_here = _RUN_HERE_PICKED if picked else _RUN_HERE_TYPED
    names = tuple(names)
    parsed = _parse(match.group(1), recipient, names, tail, run_here)
    at_sign = _AT_SIGN.search(text, match.start(1), match.end(1))
    if picked and at_sign and parsed.handling == "local":
        rest = text[at_sign.end():]
        mine = _words_taken(rest, recipient)
        # In a row picked from the menu, a line break inside or after the
        # longest known name may be part of an agent's name, and words that
        # complete another agent's name may name that agent, even when they
        # were meant as the argument. No agent takes the command then, or
        # when the tail was cut inside a word and the whole word differs.
        if (
            not mine
            or _name_meets_line_break(rest, (recipient, *names))
            or any(_words_taken(rest, known) > mine for known in names)
        ):
            return CommandWord(match.group(1), "other")
    if parsed.handling == "local" and not (parsed.name[:1].isalnum() or parsed.name.startswith("_")):
        return CommandWord()
    return parsed


def typed_command_word(text: str | None, recipient: str | None = None) -> str | None:
    return parse_typed_command(text, recipient).name or None


def is_typed_retry(text: str | None, recipient: str | None = None) -> bool:
    """Recognize a typed invocation of the bridge's retry command."""
    return typed_command_word(text, recipient) == "retry"


def alias_description(base: str, name: str) -> str:
    marker = f" (alias for /{name})"
    room = max(0, _DESCRIPTION_LIMIT - len(marker))
    return (base[:room] + marker)[:_DESCRIPTION_LIMIT]


def protected_alias_target(word: str | None) -> str | None:
    """Resolve an alias of a model, effort or speed command in the host registry."""
    alias = command_name_of(word)
    if not alias or alias in _PROTECTED_COMMANDS:
        return None
    try:
        from hermes_cli import commands
    except ImportError:
        return None
    for cmd in getattr(commands, "COMMAND_REGISTRY", ()) or ():
        name = command_name_of(getattr(cmd, "name", ""))
        aliases = getattr(cmd, "aliases", ())
        if name not in _PROTECTED_COMMANDS or not isinstance(aliases, (tuple, list, set, frozenset)):
            continue
        if any(command_name_of(a) == alias for a in aliases):
            return name
    return None


def build_manifest(native: list[dict]) -> list[dict]:
    """Merge `native` (from Hermes) with the bridge-local commands.

    - Bridge-local names always win over native names (collision resolution).
    - Native commands are deduplicated on name (first occurrence wins).
    - Descriptions are truncated to 100 chars (BGOS DB constraint).
    - Each row includes command, description and scope. Alias rows also
      include the canonical command in alias_for.

    Order: deduped native commands first (in their original order), then the
    four bridge-locals appended in insertion order.
    """
    seen: set[str] = set()
    out: list[dict] = []
    for entry in native:
        name = entry.get("command", "").strip().lower()
        if not name or name in seen or name in BRIDGE_LOCAL_COMMANDS:
            continue
        description = (entry.get("description", "") or "")[:_DESCRIPTION_LIMIT]
        row = {"command": name, "description": description, "scope": "all"}
        target = entry.get("alias_for")
        if isinstance(target, str):
            target = target.strip().lower().removeprefix("/")
            if len(target) <= 64 and _TARGET.fullmatch(target):
                row["alias_for"] = target
        out.append(row)
        seen.add(name)
    for name, desc in BRIDGE_LOCAL_COMMANDS.items():
        out.append({"command": name, "description": desc, "scope": "all"})
    return out


def fetch_hermes_native_commands(agent_route: str) -> list[dict]:
    """Return Hermes's gateway-available slash manifest for ``agent_route``.

    BGOS stores this list for the selected assistant and uses it to populate
    the composer slash picker.  The source of truth in modern Hermes is
    ``hermes_cli.commands.COMMAND_REGISTRY``.  Older drafts of this plugin
    tried to import a non-existent ``list_commands`` helper, so discovery
    always fell back to ``[]`` and BGOS showed only the three bridge-local
    commands.  Keep this function intentionally defensive so command sync
    never prevents the adapter from connecting.
    """
    del agent_route  # Hermes slash commands are currently profile-wide.

    try:  # pragma: no cover - covered with synthetic modules in tests
        from hermes_cli import commands as hc  # type: ignore
    except Exception:
        return []

    entries: list[dict] = []
    seen: set[str] = set()

    def add(name: str, description: str, *, alias_for: str | None = None) -> None:
        normalized = (name or "").strip().lower().lstrip("/")
        if not normalized or normalized in seen:
            return
        entry = {"command": normalized, "description": description or f"Run /{normalized}"}
        if alias_for:
            entry["alias_for"] = alias_for
        entries.append(entry)
        seen.add(normalized)

    try:
        registry = list(getattr(hc, "COMMAND_REGISTRY", []) or [])
        resolve_gates = getattr(hc, "_resolve_config_gates", None)
        overrides = resolve_gates() if callable(resolve_gates) else set()
        is_available = getattr(hc, "_is_gateway_available", None)
        build_description = getattr(hc, "_build_description", None)

        for cmd in registry:
            if callable(is_available) and not is_available(cmd, overrides):
                continue
            elif not callable(is_available) and getattr(cmd, "cli_only", False) and not getattr(cmd, "gateway_config_gate", None):
                continue

            name = getattr(cmd, "name", "")
            if callable(build_description):
                desc = build_description(cmd)
            else:
                args_hint = getattr(cmd, "args_hint", "") or ""
                base = getattr(cmd, "description", "") or f"Run /{name}"
                desc = f"{base} (usage: /{name} {args_hint})" if args_hint else base
            add(name, str(desc))

            aliases = getattr(cmd, "aliases", ()) or ()
            if isinstance(aliases, (list, tuple, set, frozenset)):
                for alias in aliases:
                    base = getattr(cmd, "description", "") or f"Run /{name}"
                    target = name.strip().lower().lstrip("/")
                    add(str(alias), alias_description(base, target), alias_for=target)

        iter_plugins = getattr(hc, "_iter_plugin_command_entries", None)
        if callable(iter_plugins):
            for name, description, args_hint in iter_plugins() or []:
                suffix = f" (usage: /{name} {args_hint})" if args_hint else ""
                add(name, f"{description}{suffix}")

        return entries
    except Exception:  # pragma: no cover
        # Last-ditch compatibility with older Hermes versions that expose only
        # COMMANDS = {'/help': '...'}; less precise, but still better than an
        # empty native manifest.
        try:
            for name, description in (getattr(hc, "COMMANDS", {}) or {}).items():
                add(name, str(description or ""))
            return entries
        except Exception:
            return []
