"""Capability bootstrap: BgosApi.get_capabilities + resolve_platform_hint.

resolve_platform_hint uses a SYNCHRONOUS httpx.get (it runs at plugin
registration, before the event loop). Against the async aiohttp mock server we
run it in a thread executor so the loop stays free to serve the request.
"""
from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from hermes_channel_bgos import __version__
from hermes_channel_bgos.bgos_api import BgosApi
from hermes_channel_bgos.config import BgosConfig
from hermes_channel_bgos.plugin import BGOS_PLATFORM_HINT, resolve_platform_hint

SERVED = (
    "# BGOS Channel Agent Capabilities\n"
    "(channel: hermes, canon v2026.07.11)\n\n"
    "You are talking with a human through BGOS. Reply concisely."
)


def test_custom_reply_is_click_only_in_guide():
    guide = Path(__file__).resolve().parents[1] / "docs" / "bgos-agent-capabilities.md"
    custom = next(
        line for line in guide.read_text(encoding="utf8").splitlines()
        if line.startswith("- `__custom__`")
    )
    assert "only on the click" in custom
    assert "no new message ID" in custom


def test_cardless_button_hint_in_all_copies():
    from hermes_channel_bgos.plugin import _MESSAGE_ID_HINT

    assert "[bgos button reply]" in _MESSAGE_ID_HINT
    assert _MESSAGE_ID_HINT in BGOS_PLATFORM_HINT
    root = Path(__file__).resolve().parents[1]
    for path in ("docs/bgos-agent-capabilities.md", "hermes-fork-patch/0001-bgos-integration.patch"):
        assert _MESSAGE_ID_HINT in (root / path).read_text(encoding="utf8")


async def test_get_capabilities_sends_channel_and_pairing_header(mock_bgos_server):
    api = BgosApi(
        BgosConfig(base_url=mock_bgos_server.url, pairing_token="pair_xyz")
    )
    mock_bgos_server.on("GET", "/api/v1/integrations/capabilities").respond(
        200,
        {
            "channel": "hermes",
            "version": "2026.07.11",
            "text": SERVED,
            "core": "core",
            "channelSyntax": "syntax",
        },
    )

    resp = await api.get_capabilities("hermes")

    assert resp["version"] == "2026.07.11"
    assert "BGOS Channel Agent Capabilities" in resp["text"]
    req = mock_bgos_server.last_request("GET", "/api/v1/integrations/capabilities")
    assert req.query["channel"] == "hermes"
    assert req.query["daemonVersion"] == __version__
    assert req.headers.get("X-BGOS-Pairing") == "pair_xyz"


async def test_resolve_platform_hint_prefers_served_canon(
    mock_bgos_server, monkeypatch
):
    monkeypatch.setenv("BGOS_BACKEND_URL", mock_bgos_server.url)
    monkeypatch.setenv("BGOS_API_KEY", "pair_xyz")
    monkeypatch.delenv("BGOS_DISABLE_CAPABILITIES_FETCH", raising=False)
    mock_bgos_server.on("GET", "/api/v1/integrations/capabilities").respond(
        200, {"version": "2026.07.11", "text": SERVED}
    )

    # Run the sync fetch off the loop so the async mock server can answer it.
    hint = await asyncio.get_event_loop().run_in_executor(None, resolve_platform_hint)

    assert hint.startswith(SERVED + "\n\n")
    assert "[bgos message_id=N]" in hint
    assert "Only line 1" in hint
    assert "earlier=A,B" in hint
    assert "answered_card=N" in hint
    assert "[bgos button reply]" in hint
    req = mock_bgos_server.last_request("GET", "/api/v1/integrations/capabilities")
    assert req.query["channel"] == "hermes"
    assert req.query["daemonVersion"] == __version__


async def test_resolve_platform_hint_falls_back_on_server_error(
    mock_bgos_server, monkeypatch
):
    monkeypatch.setenv("BGOS_BACKEND_URL", mock_bgos_server.url)
    monkeypatch.setenv("BGOS_API_KEY", "pair_xyz")
    monkeypatch.delenv("BGOS_DISABLE_CAPABILITIES_FETCH", raising=False)
    mock_bgos_server.on("GET", "/api/v1/integrations/capabilities").respond(
        500, {"error": "boom"}
    )

    hint = await asyncio.get_event_loop().run_in_executor(None, resolve_platform_hint)

    assert hint == BGOS_PLATFORM_HINT


async def test_resolve_platform_hint_falls_back_on_oversized_canon(
    mock_bgos_server, monkeypatch
):
    """A hostile/MITM backend returning a giant body must not be injected: the
    size cap rejects it and the bundled hint is kept (DoS + injection guard)."""
    monkeypatch.setenv("BGOS_BACKEND_URL", mock_bgos_server.url)
    monkeypatch.setenv("BGOS_API_KEY", "pair_xyz")
    monkeypatch.delenv("BGOS_DISABLE_CAPABILITIES_FETCH", raising=False)
    huge = (
        "# BGOS Channel Agent Capabilities\n" + ("x" * (300 * 1024))
    )  # > 256 KB cap
    mock_bgos_server.on("GET", "/api/v1/integrations/capabilities").respond(
        200, {"version": "evil", "text": huge}
    )

    hint = await asyncio.get_event_loop().run_in_executor(None, resolve_platform_hint)

    assert hint == BGOS_PLATFORM_HINT


def test_resolve_platform_hint_falls_back_when_unpaired(monkeypatch):
    monkeypatch.delenv("BGOS_API_KEY", raising=False)
    monkeypatch.delenv("BGOS_DISABLE_CAPABILITIES_FETCH", raising=False)
    # No token: no credential to fetch with, no network attempted.
    assert resolve_platform_hint() == BGOS_PLATFORM_HINT


def test_resolve_platform_hint_disabled_by_env(monkeypatch):
    monkeypatch.setenv("BGOS_API_KEY", "pair_xyz")
    monkeypatch.setenv("BGOS_BACKEND_URL", "http://127.0.0.1:9")  # would fail if hit
    monkeypatch.setenv("BGOS_DISABLE_CAPABILITIES_FETCH", "1")
    assert resolve_platform_hint() == BGOS_PLATFORM_HINT
    assert "[bgos message_id=N]" in BGOS_PLATFORM_HINT
    assert "Only line 1" in BGOS_PLATFORM_HINT
    assert "earlier=A,B" in BGOS_PLATFORM_HINT
    assert "answered_card=N" in BGOS_PLATFORM_HINT
