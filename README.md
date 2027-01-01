# hermes-channel-bgos

BGOS channel adapter for [Nous Research's Hermes agent](https://github.com/NousResearch/hermes-agent). A Python vendor package paired with a thin private fork of Hermes. Once installed, your Hermes agents show up inside the BGOS mobile/desktop app the same way they would on Telegram — chat, slash commands, approvals, files, the whole shape.

**Status:** Phase 1 — running in production. Message round-trips work end-to-end. Approvals render as 4-button inline bubbles. A handful of gotchas documented below.

## Canonical setup runbook

This README is the **canonical committed copy** of the BGOS partner setup runbook for Hermes hosts. The BGOS Claude Code plugin's `bgos-partner-setup` skill routes here by section anchor rather than carrying a copy of its own, and the app's setup prompts point here. The section headings below are stable deep-link targets — rename one only together with the surfaces that point at it.

## One-command install

Run this **on the server where Hermes runs**:

```bash
bash <(curl -fsSL https://raw.githubusercontent.com/BrandGrowthOS/hermes-channel-bgos/main/install.sh)
```

The installer detects the Hermes checkout and Python environment, clones/updates this plugin, installs it into the exact Hermes interpreter, registers BGOS through the modern plugin registry when available, falls back to the legacy fork patch when needed, writes the BGOS env defaults, optionally pairs with a BGOS code, restarts the gateway when it can detect the service, and finishes with `hermes-bgos-doctor`.

**Recommended: run `hermes gateway install` once.** It is what keeps the agent running: Hermes installs its own service (a systemd user unit with `Restart=always` and linger on Linux, a launchd agent with `KeepAlive` on macOS, a task on Windows), so the gateway comes back after a crash or a reboot. This plugin installs no service of its own. When the installer finds no managed gateway it says so and recommends this step. The same service is what lets plugin updates finish on their own (see [Updates at idle](#updates-at-idle-0300)).

For non-interactive installs:

```bash
BGOS_PAIR_CODE=BGOS-XXXX-XX \
BGOS_AGENTS="default:Hermes" \
bash <(curl -fsSL https://raw.githubusercontent.com/BrandGrowthOS/hermes-channel-bgos/main/install.sh)
```

`BGOS_CODE` is accepted as a synonym for the canonical `BGOS_PAIR_CODE`.

Advanced overrides: `HERMES_INSTALL`, `HERMES_PYTHON`, `REPO_DIR`, `DEVICE_LABEL`, and `HERMES_SERVICE`.

### Updating

Use the same Python interpreter that runs Hermes. The default is a dry run:

```bash
<python-that-runs-hermes> -m hermes_channel_bgos.update
```

The command identifies an editable checkout or site-packages install, fetches
the official Git refs, reports the current and target versions, prints the
incoming shortlog, snapshots the current commit or frozen pip requirement, and
prints exact apply and rollback commands. It does not change installed code
unless `--yes` is supplied:

```bash
<python-that-runs-hermes> -m hermes_channel_bgos.update --yes
```

Pin a release tag or commit with `--pin v0.26.0 --yes` or
`--pin <commit-sha> --yes`. After an applied update, the command verifies the
version in a fresh Python process and prints the detected launchd or systemd
restart command. It never executes the restart.

A pin, like the printed rollback command, leaves the checkout off `main`
(a detached HEAD), and that holds it there: the plugin's own updates (the
scheduled one and the app's Update now, which answers `pinned`) only ever
move the `main` branch. `--pin` itself never restarts, so when it checked
out a newer version than the one running, those updates still restart
onto it (that moves nothing). To take updates again, run
`git -C <checkout> checkout main` (re-running the installer does the same).

On a gateway run as a service (`hermes gateway install`), you usually do not need this command: since 0.30.0 the plugin updates itself at an idle moment and restarts through that service, on its own schedule and independent of the HOAI app's per-computer **Keep agents running** switch. To turn that off, set `BGOS_AUTO_UPDATE=off` in the env file Hermes loads and restart the gateway. See [Updates at idle](#updates-at-idle-0300).

**v0.23.0 (2026-08-04) - Install-time topology guard.** The 0.22.0 route-to-profile fix shipped and the two-agent bug still survived on a live host, because the topology around the code was broken and only a connect-time log line said so. Now `hermes-pair-bgos` refuses to pair a multi-route catalog until the host topology is real (profile per route, `gateway.multiplex_profiles` on, no stray per-profile `secrets/bgos.json`), and after the exchange it reports any other ACTIVE pairing serving the same routes (the double-answer re-pair leftover). `hermes-bgos-doctor` re-checks all of it any time, plus two deeper layers: a `SOUL.md` that Hermes's prompt-injection scanner silently replaces with a `[BLOCKED: ...]` placeholder, and sessions in `state.db` whose stored system prompt still carries that placeholder (they replay it forever). Upgrade note for existing installs: nothing changes at runtime; run `hermes-bgos-doctor` once after upgrading, and fix what it prints. If you intentionally run an exotic layout, `--skip-topology-check` preserves the old pair behavior.

**v0.10.4 (2026-05-29) — Root install + cross-process waitForReply race fix.** Adds `install.sh` so Hermes servers can install/update the BGOS channel with one command. Fixes the peer `waitForReply` echo race found by Jeff's Hermes agent: the live gateway now refreshes consumed-reply receipts written by helper processes, writes a pending marker before the HTTP request starts, waits briefly during the WS race window for that marker to become a concrete receipt, and drops only exact already-returned peer replies instead of enqueueing them into Hermes. This prevents echo chains when an external tool/cron/helper calls `send_peer(wait_for_reply=True)` while preserving legitimate later peer turns.

**v0.5.7 (2026-05-15) — Hotfix: bridge-local cursor advance.** Bridge-local slash commands (`/new`, `/status`, `/retry`, `/resume`, `/help`) were short-circuiting before the inbound cursor was persisted. The 5-second REST poll's `since_message_id` therefore stayed pinned to a stale value and kept re-fetching the same command from `/api/v1/integrations/inbound`, re-dispatching it on every tick. Caught live as 50+ "Conversation reset" acks for a single `/new`. Fix: `_save_last_id` is now called on every accepted inbound (including bridge-local) before any branch returns. If you're caught in a live loop, upgrade to 0.5.7 and restart Hermes; the cursor advances on the first tick after restart, so the loop stops within ~5s.

**v0.5.0 (2026-05-12) — Telegram-parity round.** This release closes most of the UX gap between BGOS and the Telegram channel. No fork-patch changes required.

- **Gateway-driven tool-progress UI** — emoji-prefixed tool bubbles (🔍 search, 🧠 memory, 🔧 patch, 💻 shell, ⚡…), edit-in-place streaming responses, typing indicators between long tool calls, and intermediate-streaming-preview cleanup all flow automatically because the adapter now overrides three optional `BasePlatformAdapter` methods (`edit_message`, `delete_message`, `send_typing`) — the gates Hermes's gateway probes to decide whether to drive these features. Edit calls are throttled to 1 per 1.5s per chat to mirror the Telegram pattern.
- **In-place approval bubble edits** — when a user taps an approval button, the bubble mutates in place to show the resolution (`✅ Approved once by user_42`) with the buttons removed.
- **Per-user callback authorization** — same gate as inbound text (`BGOS_ALLOW_ALL_USERS` or `BGOS_ALLOWED_USERS`). Fail-closed.
- **`send_slash_confirm` 3-button UI** — `/reload-mcp`-style slash commands that need explicit acknowledgment render with Approve Once / Always 🔒 / Cancel buttons (callback shape `sc:<choice>:<id>`).
- **`send_update_prompt`** — yes/no inline UI for Hermes's gateway update flow (stash restore, config migration).
- **Long-message splitting** — replies exceeding ~10K characters are auto-chunked with `(i/N)` continuations. Buttons + reply-to attach to chunk 1 only.
- **`format_message` MDv2-escape stripping** — Telegram-tuned prompts that emit `\,` `\!` `\.` etc. no longer leak visible backslashes through BGOS's CommonMark renderer. Real CommonMark escapes (`\*` `\_` `\[` `\(`) survive.
- **`send_multiple_images`** — bundles up to 10 images into a single multi-file POST (carousel-rendered).
- **Adaptive inbound text batching** — rapid plain-text messages from the same chat (e.g. mobile-client-split voice-memo transcripts) coalesce into one agent dispatch with an adaptive flush window (≤0.24s for short messages, up to 1.0s for the first chunk of a multi-part paste). Slash commands and file-bearing messages bypass.
- **In-app voice calls (v0.14.0)** — the adapter serves BGOS's native WebRTC voice control plane (`voice_rpc` mint / consult / dispatch, spec §6.2): call sessions are minted directly against OpenAI Realtime with the agent's persona + recent chat context baked in, mid-call consults run as real agent turns on the same session as text chat (the agent remembers the call), and async dispatches run detached with the outcome pushed to the user's Work Stream. A call carries the caller's own OpenAI key on the mint frame (`payload.openaiApiKey`), so a Home of Agents call spends THEIR OpenAI credits and needs no gateway key; `BGOS_OPENAI_API_KEY` (or `OPENAI_API_KEY`) in the gateway env is only a fallback for a standalone host — see Configuration.

Backend dependencies still in flight: `DELETE /api/v1/messages/{id}` (for streaming-preview cleanup; missing → preview stays visible, cosmetic only) and a WS `typing` event handler (missing → no typing indicator, cosmetic only). Both degrade gracefully; no exceptions.

## Contents
- [Updating](#updating)
- [Quiet mode](#quiet-mode)
- [Quick start with Claude Code (recommended)](#quick-start-with-claude-code-recommended)
- [Prerequisites](#prerequisites)
- [Manual setup](#manual-setup)
- [Configuration (env vars)](#configuration-env-vars)
- [Multiple agents on one machine](#multiple-agents-on-one-machine-routes-and-hermes-profiles)
- [First-time pairing](#first-time-pairing)
- [Peer-to-peer test/setup checklist](#peer-to-peer-testsetup-checklist)
- [Bridge-local slash commands](#bridge-local-slash-commands)
- [Approvals](#approvals)
- [Connected apps](#connected-apps)
- [Troubleshooting](#troubleshooting)
- [Architecture](#architecture)
- [Running the tests](#running-the-tests)

---

## Quiet mode

Quiet mode keeps behind-the-scenes gateway narration out of the conversation while leaving useful activity visible in BGOS cards. `tidy` is the default, so ordinary replies and normal streaming still appear as chat text.

| Gateway output | Tidy behavior |
|---|---|
| JSON call dumps and compact call-syntax lines | Append to a `tool_progress` card as completed generic rows, creating the card when needed. |
| Bare dedup tails such as `(×3)` | Are initially suppressed but do not create rows of their own. |
| A plain-text `send()` whose first nonblank line begins `❌` or `⚠️` | Renders as a soft `agent_error` card with a short first line whose leading failure symbol is removed, plus the full classified text behind the details toggle. |
| The same failure shape seen only during a streaming edit | Folds into `tool_progress` as an error row and remains covered by the fail-safe. |
| A reply beginning with `[voice consult]` or `[voice dispatch]` | Loses exactly one leading transport prefix, plus its following whitespace, before display. |
| Update prompts, slash confirmations, and `/status` | Render as assistant-sender event cards. Prompts keep the same option buttons; technical status fields live in `eventMeta.payload`. |

If the latest hidden robot text is not cleared by a later visible send, the adapter finalizes any active progress card and promotes the text's first 2,000 characters to a standard message after about 5 seconds, marking longer text `[truncated]`. This fail-safe keeps a suppressed-only turn from ending silently.

Use `/quiet off` for the current agent to select `everything`, or `/quiet on` to restore tidy mode. Nondefault per-agent overrides are stored at `$HERMES_HOME/bgos_chat_style.json`; selecting the current host default removes the redundant override. Set `BGOS_CHAT_STYLE=everything` for the host default. Everything mode is byte-for-byte the pre-quiet adapter behavior, including the legacy `slash_confirm` message type that the backend enum rejects.

---

## Quick start with Claude Code (recommended)

Setting this up by hand involves patching Hermes across ~11 files, wiring up a Python package into whatever environment Hermes is using (uv / pipx / venv / system), and getting a bunch of env vars right. Easiest path: paste the prompt below into [Claude Code](https://claude.com/claude-code) running **on the server where your Hermes lives**. It will do the setup, ask you for the missing pieces (pair code, agent routes), and confirm everything's green.

> ### Prompt to paste to Claude Code on your Hermes server
>
> I want to connect my Hermes agent to BGOS so I can chat with it from the BGOS app. Please install the [`hermes-channel-bgos`](https://github.com/BrandGrowthOS/hermes-channel-bgos) vendor package on this server and get it running with Hermes.
>
> Full task:
>
> **1. Figure out my setup.** Detect:
> - Where Hermes is installed (check `~/.hermes/hermes-agent`, `/opt/hermes*`, `which hermes`, `pipx list`, `systemctl --user list-units | grep -i hermes`).
> - Which Python environment runs Hermes (uv-managed venv at `<install>/venv/`? pipx? system?). Find the actual `python` and `pip` binaries it uses — not system pip.
> - How Hermes is normally started (systemd user service? tmux? cron?).
> - Python version — must be ≥ 3.11.
>
> Report what you find before proceeding so I can confirm.
>
> **2. Clone the vendor package.**
> ```
> git clone https://github.com/BrandGrowthOS/hermes-channel-bgos.git ~/hermes-channel-bgos
> ```
>
> **3. Register BGOS with Hermes.** **First check for plugin support:** `<correct-python> -c "import gateway.platform_registry" && echo PLUGIN_OK`.
> - **If it prints `PLUGIN_OK` (modern Hermes): skip the fork patch.** After installing the pip package (step 4), symlink the plugin in:
>   ```
>   mkdir -p ~/.hermes/plugins
>   ln -sfn ~/hermes-channel-bgos/plugins/platforms/bgos ~/.hermes/plugins/bgos
>   ```
>   No core edits, nothing to rebase. Confirm later with `hermes-bgos-doctor` (`registration: ... via plugin`).
> - **Otherwise (pre-plugin Hermes): apply the fork patch** (~80 lines of registration boilerplate) at `~/hermes-channel-bgos/hermes-fork-patch/0001-bgos-integration.patch`:
>   ```
>   cd <hermes-install-path>
>   git checkout -b bgos-integration
>   git am ~/hermes-channel-bgos/hermes-fork-patch/0001-bgos-integration.patch
>   # If that fails with "patch does not apply" (upstream drift), retry with:
>   git am --3way ~/hermes-channel-bgos/hermes-fork-patch/0001-bgos-integration.patch
>   ```
>   If you still get conflicts, stop and show me — don't guess.
>
> **4. Install the vendor package into Hermes's Python env.** Install into the **exact** interpreter that runs Hermes — pin it with `--python`:
> - **uv (primary path — most Hermes installs are uv-managed venvs):**
>   ```
>   uv pip install --python <hermes-install>/venv/bin/python -e ~/hermes-channel-bgos
>   ```
>   The `--python` flag targets Hermes's venv explicitly, so it works from any cwd and never lands in the wrong env. (uv-managed venvs usually have no `pip` binary on disk, which is why bare `pip` fails.)
> - **Regular venv with pip:** `<hermes-install>/venv/bin/pip install -e ~/hermes-channel-bgos`.
> - **pipx:** `pipx inject <hermes-package> -e ~/hermes-channel-bgos`.
> - **System Python** (last resort; Debian/Ubuntu may need `--break-system-packages`; avoid if the server also runs other Python tools).
>
> Verify with:
> ```
> <correct-python> -c "from gateway.config import Platform; print(Platform.BGOS)"
> <correct-python> -c "from gateway.platforms.bgos import BGOSAdapter; print(BGOSAdapter.__name__)"
> <correct-python> -c "import hermes_channel_bgos; print(hermes_channel_bgos.__version__)"
> ```
> All three should print successfully.
>
> **5. Ask me for a pair code.** `BGOS-XXXX-XX` is a **placeholder** — there is no real code until I generate one. Tell me to:
> - Open the BGOS app → **Integrations** → ⚡ **Hermes** card → **"Connect a new Hermes server"** — copy the generated code (looks like `BGOS-7F3A-2K`).
> - Report it back to you. **Codes expire in 10 minutes** — if I'm slow, generate a fresh one. Don't run the pair command with the literal `BGOS-XXXX-XX`.
>
> Then pair. If you already know my agent routes (ask me — see step 6), pass them with `--agents` so they're tickable in the Integrations UI immediately, even before the gateway starts:
> ```
> <correct-python> -m hermes_channel_bgos.pair_cli BGOS-XXXX-XX --device-label <this-server-hostname> --agents "default:Hermes"
> ```
> (`--agents` is optional; without it, the catalog is published when the gateway first connects.) Expected output: `Paired. Secret written to ~/.hermes/secrets/bgos.json`
>
> **6. Ask me what my Hermes agents are called.** I'll give you a list of `route:Display Name` pairs (e.g. `default:Hermes` or `hades:Hades,ramy:Ramy`). Use this for both `--agents` above and `BGOS_AGENTS` in the next step.
>
> **7. Configure Hermes's environment.** The adapter needs these env vars. Set them so they survive restarts — usually via the Hermes systemd user service's `EnvironmentFile=` directive, or a service drop-in at `~/.config/systemd/user/hermes-gateway.service.d/bgos-env.conf`:
> ```
> [Service]
> EnvironmentFile=<hermes-install>/.env
> ```
> Then create/update the `.env` (mode 0600 — contains a pairing token):
> ```
> BGOS_AGENTS=<the agents I gave you in step 6>
> BGOS_ALLOW_ALL_USERS=true
> ```
> Note `BGOS_API_KEY` is NOT strictly required — the fork patch now auto-reads the pairing token from `~/.hermes/secrets/bgos.json`. But if you're paranoid, include it too.
>
> **8. Start Hermes.** Linux systemd: `systemctl --user daemon-reload && systemctl --user restart hermes-gateway.service`. macOS launchd: `launchctl kickstart -k gui/$(id -u)/ai.hermes.gateway` (find the env file Hermes loads with `hermes config env-path` — on macOS it's usually `~/.hermes/.env`, not `<hermes-install>/.env`). Otherwise whatever launch command Kc/I use normally.
>
> **9. Verify it's alive.** Run the bundled doctor (use the same Python that runs Hermes) — it checks the install, pairing, and exposed agents in one shot:
> ```
> <correct-python> -m hermes_channel_bgos.doctor
> ```
> Everything should be `OK`/`WARN`, with `RESULT: OK`. (A `WARN` on `pairing_live` just means I haven't ticked any agents in the UI yet — see step 10.) Also confirm in Hermes's log (journalctl for systemd, or stdout):
> ```
> bgos_ws.connected pairing_id=<N> assistants=[<id>]
> BGOS catalog pushed: <route>:<Name>
> ```
> No `TypeError`, no `KeyError`, no `BGOS pairing token not found`.
>
> **10. Ask me to expose + test.** Tell me to open BGOS → **Integrations** → **Hermes** → tick the agent(s) → **Save**, then send a message to the assistant. I should see a reply within a few seconds. Exposing an agent *after* the gateway started is fine — the adapter hot-loads new agents automatically (no restart needed). If there's no reply, run `hermes-bgos-doctor` and check the `pairing_live` line.
>
> **Troubleshooting reference:** https://github.com/BrandGrowthOS/hermes-channel-bgos#troubleshooting — check this first if any step errors. Common gotchas:
> - Debian `externally-managed-environment` → you used system pip instead of Hermes's venv pip.
> - `TypeError: BasePlatformAdapter.__init__() missing 2 required positional arguments` → vendor pkg is outdated, `git pull` in `~/hermes-channel-bgos`.
> - `KeyError: 'id'` on connect → same, `git pull` and restart.
> - Hermes card's agent catalog stays empty → `BGOS_AGENTS` isn't in the restarted service's env.
> - Messages reach BGOS but never arrive at Hermes → `BGOS_ALLOW_ALL_USERS=true` missing.
> - Agent selected in BGOS but no reply, log shows `inbound for unknown assistant_id=<id>` → you exposed the agent after the gateway started. On ≥0.8.0 this self-heals within a few seconds (hot-refresh); if it persists, run `hermes-bgos-doctor`.
> - Every restart replays all message history → vendor pkg predates commit `c571cd6`, `git pull`.
>
> Report progress at each numbered step. Confirm before moving to the next one if anything's ambiguous.

That's the whole setup. When it's done, you're paired, agents are bound, messages round-trip. Rest of this README is reference material if you're doing it by hand or hitting edge cases.

---

## Prerequisites

- A running Hermes install. If you don't have one yet, set that up first — `https://github.com/NousResearch/hermes-agent`.
- Python **3.11+** (matches Hermes's own `requires-python`).
- A BGOS account with pairing codes enabled (Integrations screen → Hermes card).
- Shell access to the machine where Hermes runs. Setup is not possible from the BGOS app side alone.

---

## Manual setup

Two paths: the **plugin path** (preferred — no core edits, nothing to rebase) on modern Hermes, or the legacy **fork patch** on Hermes that predates the plugin system. Both install this vendor package into Hermes's Python.

### Step 0 — Plugin path (preferred on modern Hermes)

If your Hermes has the plugin system (`<hermes-python> -c "import gateway.platform_registry"` succeeds), **skip the fork patch entirely**:

1. Clone + install the pip package into Hermes's Python (Step 2 below):
   ```bash
   git clone https://github.com/BrandGrowthOS/hermes-channel-bgos.git ~/hermes-channel-bgos
   uv pip install --python <hermes-install>/venv/bin/python -e ~/hermes-channel-bgos
   ```
2. Make the plugin discoverable:
   ```bash
   mkdir -p ~/.hermes/plugins
   ln -sfn ~/hermes-channel-bgos/plugins/platforms/bgos ~/.hermes/plugins/bgos
   ```
3. Pair (Step 4) + set env vars (Step 5), then restart Hermes. Verify with `hermes-bgos-doctor` — the `registration` line should read `via plugin`.

One `ctx.register_platform()` call registers `Platform.BGOS` with the adapter, config, auth, **cron delivery**, prompt hint, and status — **no core-file edits and nothing to rebase on upstream updates**. If `import gateway.platform_registry` fails, your Hermes predates the plugin system — use the fork-patch path below.

### Step 1 — Apply the Hermes fork patch (legacy / pre-plugin Hermes only)

```bash
# If you're setting up Hermes from scratch, clone + install it first
# (this package assumes Hermes already works).

cd <wherever-Hermes-is-cloned>
git checkout -b bgos-integration

# Clone this vendor package (we'll install from it in step 2)
git clone https://github.com/BrandGrowthOS/hermes-channel-bgos.git ~/hermes-channel-bgos

# Apply the integration patch. Try plain am first; if upstream has
# drifted, --3way auto-merges around context shifts.
git am ~/hermes-channel-bgos/hermes-fork-patch/0001-bgos-integration.patch \
  || git am --3way ~/hermes-channel-bgos/hermes-fork-patch/0001-bgos-integration.patch
```

Patch modifies **11 files** registering `Platform.BGOS` per Hermes's `gateway/platforms/ADDING_A_PLATFORM.md` (16 candidate touch-points, several of which are no-ops on the current base). The live list is self-verifying — `git apply --numstat hermes-fork-patch/0001-bgos-integration.patch`. See [`hermes-fork-patch/FORK-NOTES.md`](hermes-fork-patch/FORK-NOTES.md) for the per-file breakdown, drift status, and the **plugin-migration path** that may soon replace this patch entirely.

### Step 2 — Install the vendor package into Hermes's Python environment

Use whichever Python actually runs your Hermes. Common cases:

**uv-managed venv at `<hermes>/venv/`** (typical for Hermes installs — the primary path):
```bash
uv pip install --python <hermes-install>/venv/bin/python -e ~/hermes-channel-bgos
```
`--python` pins the exact interpreter Hermes runs, so this works from any directory and can't land in the wrong env. `uv`-managed venvs often have no `pip` binary on disk, which is why bare `pip install` fails — use `uv pip install`.

**pipx-managed Hermes:**
```bash
pipx inject <hermes-package-name> -e ~/hermes-channel-bgos
```
Replace `<hermes-package-name>` with whatever `pipx list` calls it (e.g. `hermes-agent`).

**System Python (Debian/Ubuntu with PEP 668 guard):**
```bash
pip install --break-system-packages -e ~/hermes-channel-bgos
```
⚠️ Don't use this if your server also runs other Python tooling — it installs system-wide.

### Step 3 — Verify imports from Hermes's Python

```bash
<python-that-runs-hermes> -c "from gateway.config import Platform; assert Platform.BGOS.value == 'bgos'; print('enum OK')"
<python-that-runs-hermes> -c "from gateway.platforms.bgos import BGOSAdapter; print('shim OK:', BGOSAdapter.__name__)"
<python-that-runs-hermes> -c "import hermes_channel_bgos; print('vendor pkg:', hermes_channel_bgos.__version__)"
```

All three should succeed. If any fail with `ModuleNotFoundError`, you installed into the wrong Python.

### Step 4 — Pair

See [First-time pairing](#first-time-pairing) below.

### Step 5 — Configure env vars

See [Configuration](#configuration-env-vars) below. Add them to Hermes's systemd service's `EnvironmentFile=` or equivalent so they persist across restarts.

### Step 6 — Start Hermes and watch for success signals

```
bgos_ws.connected pairing_id=<N> assistants=[...]
BGOS catalog pushed: <route>:<Name>
```

---

## Configuration (env vars)

Put these wherever Hermes's launcher reads env. **Find the file Hermes actually loads** with:

```bash
hermes config env-path        # prints the active env file path on any platform
```

### Linux (systemd user service)

```bash
mkdir -p ~/.config/systemd/user/hermes-gateway.service.d
cat > ~/.config/systemd/user/hermes-gateway.service.d/bgos-env.conf <<EOF
[Service]
EnvironmentFile=%h/.hermes/hermes-agent/.env
EOF

# Then create the .env (mode 0600 — contains a sensitive token)
touch <hermes-install>/.env && chmod 600 <hermes-install>/.env
# Add the vars below to that file
```

Restart: `systemctl --user daemon-reload && systemctl --user restart hermes-gateway.service`.

### macOS (launchd)

On macOS, Hermes runs as a launchd agent (`ai.hermes.gateway`), and the env file is typically **`~/.hermes/.env`** (confirm with `hermes config env-path` — it may differ from `<hermes-install>/.env`). Edit that file directly (Hermes's launchd plist already loads it), then restart and verify:

```bash
# 1. Find + edit the env file Hermes loads
hermes config env-path                  # e.g. /Users/<you>/.hermes/.env
#    add the BGOS_* vars below to that file (chmod 600 it — contains a token)

# 2. Restart the gateway
launchctl kickstart -k gui/$(id -u)/ai.hermes.gateway

# 3. Verify it connected + pushed the catalog (adjust the log path to your install)
log show --predicate 'process == "hermes"' --last 2m 2>/dev/null \
  | grep -iE "bgos_ws.connected|BGOS catalog pushed" \
  || tail -n 200 ~/.hermes/logs/gateway.log | grep -iE "bgos_ws.connected|BGOS catalog pushed"
```

Then run `hermes-bgos-doctor` to confirm everything's green.

| Var | Default | Required? | What |
|---|---|---|---|
| `BGOS_API_KEY` | — | No (fallback reads secrets file) | Pairing token. Written by `hermes-pair-bgos` to `~/.hermes/secrets/bgos.json`. The fork patch auto-reads from the secrets file if this env var is absent, so you usually don't need to set it explicitly. |
| `BGOS_BACKEND_URL` | `https://api.brandgrowthos.ai` | No | BGOS backend base URL. Override only for local dev against a staging backend. |
| `BGOS_AGENTS` | — | **Yes** (or the Integrations UI stays empty) | Comma-separated `route:Display Name` pairs. e.g. `default:Hermes` or `hades:Hades,ramy:Ramy,heartbeat:Heartbeat`. Route must match what Hermes internally calls the agent (check with `hermes agents list` or your Hermes config). |
| `BGOS_AGENTS_JSON` | — | No (alternative to `BGOS_AGENTS`) | Richer JSON-list format: `'[{"agent_route":"default","name":"Hermes","description":"..."}]'`. Use when display names contain commas/colons or you want a description. |
| `BGOS_ALLOW_ALL_USERS` | `false` | **Yes** (unless you set `BGOS_ALLOWED_USERS`) | The fork's `BasePlatformAdapter._is_user_authorized` rejects all inbound messages unless this is `true`, OR the sender's Clerk user_id is in `BGOS_ALLOWED_USERS`. Without this, your messages silently never reach Hermes. |
| `BGOS_ALLOWED_USERS` | — | No (alternative) | Comma-separated Clerk user IDs authorized to chat with this Hermes. |
| `BGOS_POLL_INTERVAL` | `5` | No | Seconds between REST-poll backup checks for inbound messages. Only relevant while the WS push path has server-side gaps. Set to `0` to disable polling once WS push is reliable. |
| `BGOS_SCOPE_REFRESH_COOLDOWN` | `10` | No | Seconds between hot-refresh `whoami` calls when inbound arrives for an unknown `assistant_id` (i.e. an agent exposed after the gateway started). Lower = faster recovery; higher = less backend load. |
| `BGOS_CHAT_STYLE` | `tidy` | No | Host default for quiet mode. Only `everything` selects the pre-quiet behavior; a stored nondefault `/quiet` override takes precedence for that agent. |
| `BGOS_VOICE_NOTES` | `on` | No | Set to `off` to disable inbound voice note transcription routing. |
| `BGOS_VOICE_SETUP_CARD` | `on` | No | Set to `off` to disable the first run voice setup progress card. |
| `BGOS_STT_MODEL` | `base` | No | faster-whisper model name used only to locate the cache for the voice setup card. |
| `BGOS_OPENAI_API_KEY` | — | Fallback only | Fallback OpenAI API key (Realtime access) for minting ephemeral in-app voice-call sessions (`voice_rpc` mint, spec §6.2). A Home of Agents call already carries the caller's own key on the mint frame (`payload.openaiApiKey`) and is minted with THAT key, so this env var is used only by a standalone host, or by a backend predating the per-user key. Falls back to `OPENAI_API_KEY`. With neither a caller key nor an env key, voice calls fail with a descriptive "voice not configured" error; text chat is unaffected. |
| `BGOS_VOICE_MODEL` | `gpt-realtime-2.1` | No | OpenAI Realtime model for in-app voice calls. |
| `BGOS_VOICE_VOICE` | `marin` | No | OpenAI Realtime voice name for in-app voice calls. |
| `BGOS_VOICE_PERSONA` | head of `$HERMES_HOME/SOUL.md` | No | Extra persona text baked into the voice session instructions. Defaults to the first ~4000 chars of the profile's `SOUL.md` when unset. |
| `BGOS_AUTO_UPDATE` | on | No | Set to `off` (or `0`, `false`, `no`) to stop this plugin updating itself: no scheduled apply at an idle moment, and the app's Update now answers `updates_disabled`. Independent of the HOAI app's Keep agents running switch. See [Updates at idle](#updates-at-idle-0300). |
| `HERMES_HOME` | `~/.hermes` | No | Root for Hermes config + secrets + the persisted per-agent cursors (`bgos_last_ids.json`) and `bgos_chat_style.json` preferences. **For a named-profile Hermes install, point this at the profile dir** (e.g. `~/.hermes/profiles/david`) so the secrets file, cursor, preferences, and systemd `EnvironmentFile=` all resolve under the same root. |

**Minimum working `.env`:**
```bash
BGOS_AGENTS=default:Hermes
BGOS_ALLOW_ALL_USERS=true
```

---

## Multiple agents on one machine (routes and Hermes profiles)

Two or more BGOS agents on one host each need their own persona, memory,
skills, and credentials. The adapter maps each assistant's `agent_route` to
the **Hermes profile of the same name** and stamps it on the inbound turn,
so Hermes serves that turn from `~/.hermes/profiles/<route>/`.

Exactly **two topologies are supported**. Pick one BEFORE pairing. Since
0.23.0 the pair CLI checks the host against the declared catalog and
**refuses to pair a multi-agent catalog into a half-built topology**,
printing the exact fix for each problem (override with
`--skip-topology-check` only if you know why).

**Topology A (recommended): one gateway, one pairing, multiplexed
profiles.** One gateway process serves every agent; each non-default route
is served by the Hermes profile of the same name. One `secrets/bgos.json`
under `~/.hermes/` and NONE under any `~/.hermes/profiles/<route>/`.

**Topology B: one gateway process per profile, each with its own
pairing.** `hermes -p shadow gateway run` sets `HERMES_HOME` to the profile
dir for the whole process, so each daemon has its own `secrets/bgos.json`,
cursor, and persona, and each is paired separately with a SINGLE-route
catalog. No multiplexing involved. A route must never appear on two
pairings' catalogs at once, and two processes must never share one
`HERMES_HOME`: either way every message is answered twice.

### Topology A, step by step (copy-paste, using routes `default` + `shadow`)

```bash
# 1. One Hermes profile per NON-default route. The route name IS the
#    profile name. Give each its own persona.
hermes profile create shadow
$EDITOR ~/.hermes/profiles/shadow/SOUL.md

# 2. Let one gateway serve several profiles.
hermes config set gateway.multiplex_profiles true

# 3. Make sure no profile carries a leftover per-profile pairing file
#    (topology A has exactly ONE, at ~/.hermes/secrets/bgos.json).
ls ~/.hermes/profiles/*/secrets/bgos.json 2>/dev/null   # should print nothing

# 4. Pair ONE pairing whose catalog lists EVERY route.
#    (Get the BGOS-XXXX-XX code from BGOS -> Integrations -> Hermes.)
hermes-pair-bgos BGOS-XXXX-XX --device-label $(hostname -s) \
  --agents "default:Achilles,shadow:Shadow"

# 5. Restart the gateway, then verify everything any time.
hermes-bgos-doctor
```

Set the same catalog in the gateway env (`BGOS_AGENTS=default:Achilles,shadow:Shadow`)
and tick both agents on the SAME pairing in BGOS Integrations.

### What the guard checks, and the symptom each miss produces

The pair CLI enforces these at pair time; `hermes-bgos-doctor` re-checks
them any time. Each row is a real failure mode from the 2026-08-04
two-agent incident:

| Misconfiguration | Symptom in the chat |
|---|---|
| No Hermes profile named after a non-default route (or no `SOUL.md` in it) | Message to Shadow is answered by Achilles (wrong persona) |
| `gateway.multiplex_profiles` off with 2+ routes | Message to Shadow is answered by Achilles, for every route |
| Stray `~/.hermes/profiles/<route>/secrets/bgos.json` in topology A | Every reply arrives twice |
| A second ACTIVE pairing with the same agent catalog (re-pair leftover) | Every reply arrives twice |

See the Troubleshooting section for two more layers (a threat-scanner
blocked `SOUL.md`, and stale per-session prompts) that produce the same
symptoms with none of the causes above.

---

### Which agent is this? Identity on a multi-agent host

The Hermes profile above decides which persona serves a turn. This section is a
different question: how the **connector** knows which assistant it is. On a host
running one agent it never comes up. On a host running several it is the thing
that bites.

**Give every agent its own folder.** Not a convention, a requirement. A Claude
Code session started with `--continue` resumes the most recent conversation *in
its working directory*, not its own. Two agents sharing a folder means
restarting one can bring it back as its neighbour, with the wrong identity and
the wrong memory. That has happened: six agents restarted, and all six resumed a
single agent's conversation.

**Identity resolves in this order, first match wins:**

| order | source | how you set it |
|---|---|---|
| 1 | `BGOS_CREDENTIALS_PATH` | an explicit path, rarely needed |
| 2 | `BGOS_ASSISTANT_ID` | env var, usually in the folder's `.mcp.json` |
| 3 | folder pin | a `.bgos-agent-id` file in the agent's folder, containing just the assistant id |
| 4 | sole credentials file | only when the host has exactly one |

**Set the folder pin even when the env var already works**, and this is the part
people skip. An env-pinned agent on a host with several credential files is
resolving by rule 2 and nothing else. Remove that variable, whether by tidying a
config, copying a folder, or launching from a different shell, and resolution
falls to rule 4, finds several candidates, and **refuses**. The daemon does not
degrade, it exits. A host in that state boots perfectly today and its logs look
identical to a robust one.

Writing the pin costs one command per agent and removes the whole class:

```bash
echo -n "<assistant-id>" > /path/to/that/agent/.bgos-agent-id
```

**Check it rather than assume it.** The pin must name a credentials file that
actually exists (`~/.bgos-agent/credentials-<id>.json`). A pin pointing at a
missing file is treated as stale and skipped, so a pin that looks right and
resolves to nothing is worse than no pin at all. If your agent predates
per-assistant credential files it may still be on the legacy
`~/.bgos-agent/credentials.json`, in which case copy it to the per-assistant
name before pinning.

**Never commit `.bgos-agent-id`.** It names which assistant runs from a
directory, so a committed one pins every clone of that repo to the same agent.


## First-time pairing

> **Two or more agents on this machine?** Do the numbered flow in
> [Multiple agents on one machine](#multiple-agents-on-one-machine-routes-and-hermes-profiles)
> FIRST, then come back here for step 1. Since 0.23.0 the pair CLI refuses
> to pair a multi-agent catalog until that topology is in place, and after
> pairing it reports any other active pairing that would answer the same
> agents twice.

1. In BGOS → **Integrations** → ⚡ **Hermes card** → **"Connect a new Hermes server"**. Copy the generated code. `BGOS-XXXX-XX` throughout this README is a **placeholder** — your real code looks like `BGOS-7F3A-2K`. It **expires in 10 minutes**; generate a fresh one if it lapses.

2. On the Hermes server, run — using the same Python that runs Hermes:
   ```bash
   <hermes-python> -m hermes_channel_bgos.pair_cli BGOS-XXXX-XX --device-label <this-server-hostname>
   ```
   Or, if `hermes-pair-bgos` is on the same PATH as Hermes:
   ```bash
   hermes-pair-bgos BGOS-XXXX-XX --device-label <this-server-hostname>
   ```
   Expected output: `Paired. Secret written to ~/.hermes/secrets/bgos.json` (mode 0600).

   Two optional flags make this smoother:
   - `--agents "default:Hermes"` (or a comma list) publishes the agent catalog **at pair time**, so the agents are tickable in the Integrations UI before the gateway even starts.
   - `--wait-for-exposure` then polls until you tick an agent in BGOS and prints the bound assistants — handy when scripting the whole flow:
     ```bash
     hermes-pair-bgos BGOS-XXXX-XX --device-label <host> --agents "default:Hermes" --wait-for-exposure
     ```

3. Back in BGOS → Integrations → the Hermes card shows your server under **Paired devices**. With the catalog published (via `--agents` or once the gateway connects), the **"Pick which agents to expose"** checklist populates; tick what you want, click Save, and those agents appear as assistants in your sidebar. Exposing an agent *after* the gateway is already running is fine — the adapter hot-loads new agents automatically (≥0.8.0), no restart required. Verify any time with `hermes-bgos-doctor`.

4. Open the assistant's chat in the app and send a message. You should see a reply within a few seconds.

---

## Peer-to-peer test/setup checklist

After installing or updating the plugin, use the BGOS peer endpoints exactly in this order. All calls use the Hermes/BGOS pairing token plus `X-Caller-Assistant-Id` for the agent that is initiating the test.

1. List peers:
   ```http
   GET /api/v1/peers
   X-BGOS-Pairing: <pairing-token>
   X-Caller-Assistant-Id: <callerAssistantId>
   ```
2. Confirm the target assistant exists and has `introduced: true`.
   - If `introduced: false`, stop. Do **not** create an introduction from the integration. Return `status="requires_introduction"` and tell the user to enable **Agent Permissions** manually in BGOS.
3. Check presence:
   ```http
   GET /api/v1/peers/:targetAssistantId/status
   X-Caller-Assistant-Id: <callerAssistantId>
   ```
   Confirm `online: true` before expecting a one-shot reply.
4. Send through the peer endpoint, not `/messages`:
   ```http
   POST /api/v1/peers/:targetAssistantId/send
   X-Caller-Assistant-Id: <callerAssistantId>
   Content-Type: application/json

   {
     "text": "Peer routing smoke test. Please reply once.",
     "parentMessageId": 12345,
     "waitForReply": true,
     "timeoutSeconds": 50,
     "turnState": "expecting_reply"
   }
   ```

Required send-body rules:
- `parentMessageId` is mandatory. It must point to one of the caller agent's previous visible messages in the current parent/main chat. BGOS uses it to anchor the side-thread card.
- `waitForReply` may be `true` or `false`.
- `timeoutSeconds` is currently capped at **50**. Older examples that mention 85 are wrong. Client helpers clamp to 50 before sending.
- `turnState` must be one of `expecting_reply`, `more_coming`, or `final`.

If `waitForReply=true`, the response should include both `conversationId` and `reply`. The plugin records `{conversationId, sideThreadChatId, sentMessageId, returnedReplyMessageId, targetAssistantId}` so the same reply can be marked seen and suppressed if it later arrives over WS or polling. This prevents a2a echo loops and ping-pong between two Hermes/BGOS plugins. If `waitForReply=false`, the later peer reply is delivered normally.

Diagnostics if a one-shot test fails:
1. `GET /api/v1/peers`
2. Confirm the target exists and `introduced=true`.
3. `GET /api/v1/peers/:id/status` and confirm `online=true`.
4. `POST /api/v1/peers/:id/send`.
5. If `waitForReply=true`, verify the response contains `reply` and `conversationId`.
6. Inspect the side thread with `GET /api/v1/chats/:id` and `GET /api/v1/chats/:id/messages` using `sideThreadChatId` from the send response.

Security boundary: pairing/integration tokens may read peer and introduction status, but must never create, update, or delete introductions. Only the authenticated user in BGOS should enable Agent Permissions.

## Bridge-local slash commands

Four commands are handled by this adapter locally; they never reach your Hermes agent. Useful in every paired chat:

| Command | What it does |
|---|---|
| `/new` | Reset this chat's conversation binding. Your next message starts fresh. |
| `/retry` | Resend the last user message in this chat through the agent. |
| `/status` | Show connection health. Tidy mode keeps pairing, cursor, and approval details in the event card payload. |
| `/quiet on|off` | Select tidy or everything mode for this agent. With no argument, report the current style. |

Everything else (`/help`, `/stop`, `/approve`, `/deny`, etc.) goes straight to Hermes as-is.

---

## Approvals

When your Hermes agent wants to run a dangerous command (shell exec, file write, etc.), the gateway renders an approval prompt with 4 buttons — same behavior as Telegram:

- **Allow once** — this command only
- **Allow for session** — any similar command until the session ends
- **Always allow** — never ask again for this tool
- **Deny** — kill the command

Hermes's default timeout is 60s, fail-closed. If you miss the window, the command is denied.

The adapter has a 15-second hard budget to post the approval bubble; if BGOS is slow, Hermes falls back to posting a plain-text "`/approve` or `/deny`" prompt.

Each card answers only the request it shows. On hermes-agent v0.22.6 and later the gateway passes the request id with every card, and a tap resolves that request (with `tools.approval.resolve_gateway_approval_card` on v0.23.0 and later, with `resolve_gateway_approval(..., request_id=...)` on v0.22.6 and v0.22.7). A tap on a card whose request already settled (timed out, answered with a typed `/approve`) approves nothing, the bubble reads "Approval expired", and a newer request stays pending. A tap is also bound to the BGOS message its card was posted as, so a card left over from before a gateway restart or an adapter rebuild never answers a newer card that reuses its id. On an older Hermes, which sends no request id, a tap resolves the oldest pending request of the session as before.

---

## Connected apps

The owner chooses which apps each agent can use. In the owner's private chat,
`apps_list` shows the granted connections and their status. `apps_tools` lists
actions and their input schemas. It accepts optional `app`, `search` and
`cursor` fields. Pass the returned `nextCursor` as `cursor` to read another page.

`apps_run` takes the `connectionId` from the list, the `tool` name from the
catalog and an `arguments` object. Use `{}` for an action with no inputs.
Reads run directly. For a change, the owner gets an approval card. While it is
pending, nothing has run yet. Wait for the same call to finish. If it times
out or the result is uncertain, do not submit it again automatically. BGOS
records every action attempt.

The gateway uses its existing pairing and a signing identity for the addressed
agent. Store the JSON returned by the owner's BGOS signing key provisioning
in the pairing profile's `secrets/bgos-signing-<assistantId>.json`. Keep this
file readable only by the gateway account (mode `0600` on Unix). It contains
the agent's `keyId` and `privateKey`. A missing identity is reported before an
app request is sent.

## Troubleshooting

Every issue below was caught during real-world integration testing. If something breaks, check here first.

### Install / environment

**`error: externally-managed-environment` (Debian/Ubuntu).** You're running `pip install` against system Python with PEP 668 active. You want Hermes's Python, not the system one. Use `<hermes-install>/venv/bin/pip`, `uv pip install -e ...` from inside the Hermes dir, or `pipx inject` — not bare `pip`.

**`hermes-pair-bgos: command not found`.** The console script didn't land on PATH (usually because you installed into a venv whose `bin/` isn't on `$PATH`). Invoke via module instead:
```bash
<hermes-python> -m hermes_channel_bgos.pair_cli BGOS-XXXX-XX --device-label <label>
```

**uv-managed venv has no `pip`.** Use `uv pip install -e ~/hermes-channel-bgos` from inside the Hermes directory. `uv` manages the install itself; there's no pip binary on disk.

### Hermes startup

**`TypeError: BasePlatformAdapter.__init__() missing 2 required positional arguments: 'config' and 'platform'`.** Your vendor pkg is older than commit `1416948`. `cd ~/hermes-channel-bgos && git pull` then restart Hermes.

**`KeyError: 'id'` during `BGOSAdapter.connect()`.** Vendor pkg is older than commit `b73edd6` (read assistant_id from whoami, not id). `git pull` then restart.

**`BGOS pairing token not found`.** The adapter couldn't find a pairing token anywhere — not in env, not in secrets file. Did you run `hermes-pair-bgos`? Is `HERMES_HOME` pointing to a different dir than where the pair CLI wrote? Check:
```bash
ls -la ~/.hermes/secrets/bgos.json
```
If that exists and is non-empty, the adapter should pick it up automatically.

### Runtime — message flow

**Every Hermes restart sends duplicate replies forever.** You're on a vendor pkg older than `c571cd6`. The first-connect backfill was hardcoded to `since_message_id=0`, replaying all history on every restart. `git pull` and restart. Newer versions persist the cursors to `~/.hermes/bgos_last_ids.json` (one per agent; versions before 0.32.0 used a single `~/.hermes/bgos_last_id`).

**Hermes card's agent checklist stays empty.** The adapter on connect logs:
```
no Hermes agents discovered — Hermes Integrations card will show an empty catalog
```
Fix: set `BGOS_AGENTS=<route>:<Display Name>` in the systemd env. Restart. Re-check logs for `BGOS catalog pushed: <route>:<Name>`.

**BGOS shows the server connected and the agent selected, but messages get no reply; log shows `inbound for unknown assistant_id=<id>`.** The agent was exposed *after* the gateway started, so the running adapter hadn't cached that assistant id. On **≥0.8.0** the adapter hot-refreshes the pairing scope on the first such message and self-heals within ~one poll cycle — no restart needed (tune via `BGOS_SCOPE_REFRESH_COOLDOWN`). On older versions, restart the gateway once. Confirm with `hermes-bgos-doctor` — the `pairing_live` line lists the exposed assistants the adapter can see.

**Messages sent from BGOS never reach Hermes, but `/api/v1/integrations/inbound` REST endpoint shows them.** Most likely `BGOS_ALLOW_ALL_USERS=true` isn't set. The fork's auth gate silently drops inbound messages otherwise. There's also a known server-side WS-push gap that the adapter works around via a 5-second REST-poll loop (see `BGOS_POLL_INTERVAL`). If neither helps, tail Hermes's log for `bgos_ws` and `is_user_authorized` lines.

**`401 PAIRING_REVOKED` in the adapter log.** Someone (you?) revoked the pairing in BGOS. Delete `~/.hermes/secrets/bgos.json`, generate a new code, re-run `hermes-pair-bgos`.

**WS connected but immediately disconnected.** Token mismatch or server-side auth reject. The adapter's pairing token got overwritten or corrupted. Re-pair.

### Multi-agent routing (wrong persona / double replies / persona gone)

Run `hermes-bgos-doctor` first: since 0.23.0 it checks every row in this
table and prints the matching fix. Symptom to cause to command:

| Symptom | Cause | Fix |
|---|---|---|
| Message to agent B is answered by agent A (wrong persona) | No Hermes profile named after B's route, or the profile has no `SOUL.md` | `hermes profile create <route>`, write its `SOUL.md`, restart the gateway |
| EVERY non-default agent answers as the active profile | `gateway.multiplex_profiles` is off | `hermes config set gateway.multiplex_profiles true`, restart the gateway |
| Every reply arrives twice | Stale `~/.hermes/profiles/<route>/secrets/bgos.json` makes a second adapter connect with the same pairing | `rm` that file (topology A keeps exactly one pairing file, at `~/.hermes/secrets/bgos.json`), restart |
| Every reply arrives twice | TWO active pairings carry the same agent catalog (re-pair leftover) | BGOS -> Integrations -> Hermes -> Paired devices -> revoke the stale one |
| Agent answers with NO persona (generic voice), routing all correct | Hermes's prompt-injection scanner blocked the `SOUL.md` and silently replaced it with a `[BLOCKED: ...]` placeholder at prompt build. Its `known_c2_framework` pattern matches the words `cobalt strike`, `sliver`, `havoc`, `mythic`, `metasploit`, `brainworm` even in ordinary English ("controlled mythic weight" trips it) | Reword the matched phrase in `SOUL.md` (swap the word, e.g. "mythic" to "mythical"), then clear stale session prompts (next row) |
| A fix above "did not take" on an EXISTING chat | Hermes reuses a continuing session's STORED system prompt byte for byte, so sessions born under the broken state replay it forever | Send `/new` in each affected chat, or stop the gateway and run `sqlite3 ~/.hermes/state.db "UPDATE sessions SET system_prompt = NULL WHERE system_prompt LIKE '%[BLOCKED:%'"` (the next turn rebuilds the prompt) |

The doctor's `topology_soul_blocked` check runs the SOUL files through
Hermes's own scanner (when run from Hermes's Python env), and
`topology_stale_blocked_sessions` counts affected sessions in `state.db`,
so both hidden layers surface without reading any log.

### Outbound messages

**Hermes replies silently 400 on the backend.** Wire-format drift — your vendor pkg predates `834ad9d` (camelCase sender/messageType, correct option/file shape). `git pull` and restart.

**Approval bubbles render as plain text.** Backend doesn't yet accept `approvalMeta` / `style` / `row_index` on messages (Phase F backend work). The prompt still gets through; just without the colored buttons. Deny / approve by clicking the button text — it'll still work as a regular callback.

### Systemd / environment

**Env vars set via `systemctl --user set-environment` get lost on reboot.** Expected — that's a runtime-only mechanism. Persist via a drop-in with `EnvironmentFile=`:
```
~/.config/systemd/user/hermes-gateway.service.d/bgos-env.conf:
[Service]
EnvironmentFile=<hermes-install>/.env
```
Then `systemctl --user daemon-reload && systemctl --user restart hermes-gateway.service`.

**`hermes status` shows BGOS ✗ even though the adapter is running.** Display-only bug in Hermes CLI — it re-evaluates config from scratch in a separate process, doesn't see the running service's runtime env. Check via `journalctl --user -u hermes-gateway | grep bgos_ws.connected` instead.

---

## Architecture

- `BgosApi` (`bgos_api.py`) — async httpx client for the BGOS backend's integration endpoints. Sends `X-BGOS-Pairing` on every authenticated call. Wire format matches backend DTOs: camelCase (`chatId`, `messageType`, `approvalMeta`), options `{text, callbackData, style?}`, files `{fileName, fileMimeType, fileData? | s3Key?}`.
- `BgosWs` (`bgos_ws.py`) — python-socketio client. Handshake with `?pairingToken=…`, joins `pairing:<id>` + `assistant:<id>` rooms, exponential-backoff reconnect, REST backfill hook on reconnect.
- `BGOSAdapter` (`bgos_adapter.py`) — subclass of `BasePlatformAdapter`. Resolves config from (priority order) BgosConfig → Hermes config attrs → env vars → `~/.hermes/secrets/bgos.json`. Implements the 4 abstract methods + optional `send_image/voice/video/document/animation` + `send_exec_approval` with 4-button Telegram parity.
- `StateStore` (`state_store.py`) — in-process state: assistant→route map, retry cache, conversation bindings. Not persisted; rebuilt from `whoami()` + REST backfill on reconnect. When inbound arrives for an unknown `assistant_id`, the adapter re-runs `whoami()` and reconciles the map in place (hot-refresh), so agents exposed after startup work without a restart.
- `bgos_last_ids.json` (`$HERMES_HOME/bgos_last_ids.json`, `cursors.py`): persisted cursor for the last seen message id, ONE PER AGENT (assistant id). Each monotonically advances. Prevents history-replay on restart, and lets two agents on one gateway each receive a message addressed to both. The pre-0.32.0 single `bgos_last_id` is migrated once on first start.
- `bgos_held_taps.json` (`$HERMES_HOME/bgos_held_taps.json`): button taps held while a gateway update question waits in their chat (0.32.7). A tap is never sent twice by the server, so the fields the agent needs of it are kept here until the agent has it. Held messages need no copy: their ids are recorded in `bgos_held_rows.json` and a restart fetches them again. Both are kept for a day at most; what is given up then is logged.
- `commands_sync.py`: merges Hermes's native slash manifest with the 4 bridge-local commands, then pushes it via `PUT /integrations/assistants/:id/commands`.
- `agents.py` — shared `route:Display Name` spec parser + env enumeration; the single source of truth used by the adapter's catalog push, the pair CLI's `--agents`, and the doctor.
- `pair_cli.py` — the `hermes-pair-bgos` console script (`--agents` publishes the catalog at pair time; `--wait-for-exposure` polls until you tick agents).
- `doctor.py` — the `hermes-bgos-doctor` console script. Non-interactive health check (package, fork patch, pairing token, env, catalog, live `whoami`, gateway process) with inline fixes; `--json` for scripted/agent use, exit 1 on any FAIL.
- `hermes-fork-patch/` — the one-time fork patch (`0001-bgos-integration.patch`) + notes.

Full design spec: [`../docs/superpowers/specs/2026-04-23-hermes-bgos-integration-design.md`](../docs/superpowers/specs/2026-04-23-hermes-bgos-integration-design.md) (in the BGOS monorepo).

---

## Running the tests

```bash
cd hermes-channel-bgos
python -m venv .venv
.venv/Scripts/activate          # Windows
# source .venv/bin/activate     # POSIX
pip install -e ".[dev]"
pytest -v
```

Expected on v0.5.0: **153 passed, 1 skipped**. The reconnect test needs a real BGOS backend.

## One-click updates (0.29.0)

BGOS can request a plugin update from its existing update control. The daemon reports progress and fetches only the official plugin repository, preserving dirty local checkouts and refusing cross-major updates. An active chat, voice, board or peer operation defers the update instead of being interrupted.

Only a verified supervisor owning this process can restart automatically: a systemd user service, or (since 0.30.0) the launchd job on macOS. Other hosts keep running and report the downloaded update as staged until the operator restarts the gateway. Restart scheduling failures are reported immediately. This updates the channel plugin; it does not upgrade the Hermes host itself. The recent custom call context and opening sentence support remain available.

## Updates at idle (0.30.0)

**Hermes updates this plugin by itself, on its own schedule.** When the gateway runs under a verified supervisor (the service `hermes gateway install` creates: a systemd user unit, or a launchd job on macOS), the plugin downloads a newer version and restarts onto it at an idle moment, with nobody pressing Update now. This does not depend on the HOAI app's per-computer **Keep agents running** switch: that switch is how the HOAI watcher keeps the Claude Code agents on a computer supervised and updated, and turning it on or off changes nothing here (Hermes, like Codex, keeps itself up to date). A host with no verified supervisor never updates itself.

**To turn it off**, set `BGOS_AUTO_UPDATE=off` in the env file Hermes loads (`hermes config env-path`) and restart the gateway. That stops the scheduled apply and also makes the app's Update now answer `updates_disabled`. Remove the line (or set it to `on`) to turn it back on.

- **macOS restarts.** Besides a verified systemd user unit, a launchd job counts as relaunch authority when `launchctl print` of `ai.hermes.gateway` (or `ai.hermes.gateway-<profile>` for a named profile home) reports this very process as its `pid`, or the pid of Hermes's stderr timestamp wrapper (`python -m hermes_cli.stderr_timestamp`, which `hermes gateway install` puts in front of the gateway since August 2026) when that wrapper is this process's parent: it passes the stop on to the gateway. Both launchd domains are asked, `gui/<uid>` first, then `user/<uid>` (where Hermes loads the gateway from an SSH or Background session), and the restart addresses the one that owns this process. The restart is a detached, 2 second delayed `launchctl kickstart -k`, never a plain exit: a LaunchAgent with `KeepAlive {SuccessfulExit: false}` does not relaunch a clean exit. The heartbeat reports `supervised: launchd`. Update now uses the same rule.
- **Scheduled apply.** When the daily check finds a newer version with the same major (or a downloaded update is already staged), `BGOS_AUTO_UPDATE` is not off, and a verified supervisor exists, the gateway waits for a safe moment, then downloads the update (or skips straight to the restart when it is already staged) and restarts through that supervisor.
- **Pins hold.** The update only ever moves the `main` branch. A checkout that is not on `main` (a `--pin`, the printed rollback command, or a branch of your own) is left exactly where it is: the scheduled apply pulls nothing and waits quietly (logged once as `reason=pinned`), clears a failure it reported before the pin (`scheduled_update_exhausted` included), and Update now answers `pinned`. One step still happens: `--pin` does not restart, so when it checked out a newer version of the same major than the one running, the next safe moment (or Update now) restarts onto it, which moves nothing, with the same 3 restart limit. A rollback to an older version is never restarted onto for you. `git -C <checkout> checkout main` takes updates again.
- **Soak.** The scheduled apply takes a version only once the commit it would merge has been on `origin/main` for 24 hours (its git committer time), so a bad release can be pulled before every supervised host takes it unattended. Until then it waits quietly (logged as `reason=soak`). Update now does not wait: a person asked for it.
- **Safe moment.** No active session, no pending voice, board, peer, doctor, profile or batched text work, and no running Hermes background process (a terminal command started with `background=true`; older Hermes builds without the process registry skip this check and log it once), held for 10 minutes without a break, and no message in or out for 10 minutes. This covers every BGOS agent in the gateway process (multiplexed profiles) and the work the Hermes gateway itself runs: a turn of any profile, an API server run, a live session on any platform of any profile, and a running Hermes cron job (cron jobs run inside the gateway process, so a restart would cut them off). When the gateway cannot answer, that counts as busy. Update now refuses on the same busy definition (`agent_busy`, or `background_job` for a cron job or background process). It is checked again after the download and right before the restart; work that arrives keeps the update staged for the next safe moment. A turn is never cancelled or interrupted.
- **No new work once the restart is committed.** From the last busy check to the end of the process, new inbound messages are not taken: the saved message cursor does not move, so the restarted gateway is handed them again. Approval answers still go through. If the restart never comes, intake reopens after 2 minutes and fetches what was held at the next poll, or sooner, before a new message, tap or callback goes to the agent; button taps, which the backend sends only once, are kept in memory meanwhile and delivered then, each in its place among the held messages (a tap after a typed message reaches the agent after it, and when that fetch fails it stays in memory for the next one).
- **Progress.** A run nobody asked for has no update request to report to, so it logs `scheduled update stage=...` (the Update now stage names) and sends a heartbeat at once when the update is staged or about to restart, so the app sees the pending version straight away. Failures wait 30 minutes before the next try, and a version that fails to come up after 3 restarts is left for a person (the count lives in `$HERMES_HOME/bgos_scheduled_update.json`).
- **Failures reach the pairing.** A failed run (download, crash or restart) sets the pairing's last error to `scheduled_update_failed`, and a version that used its 3 restarts sets `scheduled_update_exhausted`, each with a short message naming the version. The first heartbeat after the update lands clears it. A heartbeat that carries a failure or its clear goes out at least 11 seconds after the previous one, because the backend stores at most one heartbeat per pairing every 10 seconds. The last reported failure is kept in `$HERMES_HOME/bgos_scheduled_update_error.json`, so a restart can say it again. When the scheduled apply no longer runs on the host (`BGOS_AUTO_UPDATE=off`, no verified supervisor, or a pinned checkout), the stored failure is withdrawn the same way, once. Both codes are standing conditions, not events: they stay set until the plugin itself clears them. The HOAI app shows a pairing error only while it is newer than the agent's last contact (or the agent is silent for 2 minutes), and a live agent polls every 5 seconds, so the app shows these two codes only once it treats them as standing (shown for as long as they are set).
- **Unsupervised hosts are unchanged.** Without a verified supervisor nothing is downloaded and nothing exits on its own; Update now still stages the update for the operator's next restart.

## App control and Work Stream (0.31.0)

Hermes agents can now steer the HOAI call screen and settle Work Stream tasks, the two things the Claude Code channel already reached through backend routes. Both are reply markers the adapter strips from what the user reads and turns into the same wire calls, authenticated as this pairing.

- **`[[BGOS_UI]]action[[/BGOS_UI]]`** (or `action | target` for a card) during a live voice call becomes `POST /api/v1/integrations/voice-sessions/:sessionId/ui-action`. Actions are the backend whitelist: `show_work_stream`, `hide_work_stream`, `open_transcript`, `close_transcript`, `expand_card`, `show_card_steps`, `open_chat`, `close_chat`; at most 3 per reply. The session id comes from the backend's own consult and dispatch frames for that chat (`payload.voiceSessionId`), never from the agent, and the backend refuses a session this pairing does not own or that is no longer live. With no call known for the chat nothing is sent.
- **`[[BGOS_TASK]]{"taskId":"<id>","result":"<text>","failed":false}[[/BGOS_TASK]]`** becomes `POST /api/v1/integrations/voice-tasks/:taskId/result` with the same body the Claude Code `complete_voice_task` tool sends. A dispatch run's reply is still reported automatically; the marker is for marking a task failed or giving the Work Stream its own result, and the automatic report is skipped for a task it settled.
- Malformed blocks are stripped and logged, never executed. Streaming previews hide the markers; they run once, on the final message (a fresh send or the finalize edit). Blocks in fenced or inline code never run. Out-of-process (cron) sends only strip them.

## Per-agent poll cursors (0.32.0)

The poll cursor is kept per agent (per assistant id), not per gateway. The backend serves a message addressed to several agents as one poll row per agent, all with the same message id, so one shared cursor (and an id-only duplicate guard) let the first agent's row hide the others': dropped as a duplicate in the same poll, or never fetched again after a restart between the two agents' turns. Now:

- The poll starts from the lowest cursor of the agents this gateway serves, and each returned row is kept only past its own agent's cursor. The duplicate guard is per (agent, message).
- An agent with no row in a poll is carried up to what the poll covered, so an idle agent never pins the window and starves the others.
- The cursors live in `$HERMES_HOME/bgos_last_ids.json`. On first start under 0.32.0 the old single `bgos_last_id` is migrated: every agent known at the first poll starts from its value, so nothing newer than the old cursor is replayed or skipped (a copy a still-pending second agent had at exactly the old cursor id is the one case the old single cursor had already lost). An agent exposed later starts at the newest consumed id. The old file is left in place and no longer written; a downgrade resumes from that frozen value (the backfill storm guard fast-forwards past anything beyond its limit).
- A WS reconnect backfills from the lowest agent cursor, not from the highest id the socket saw.
- Live WS pushes batch text per (chat, agent): a message addressed to two agents in one chat arrives as one event per agent, and they no longer coalesce into one dispatch.
- Inbound messages have no separate acknowledgement call: the persisted cursor is the acknowledgement. A message held for a gateway update question (0.32.7) moves the cursor too, so it does not hold the poll back; its record in `bgos_held_rows.json` is what brings it back after a restart (up to 1000 records, for up to a day). An older version does not read that file, so going back to one drops what was held, as that version always did.
- A row for an assistant that is still unknown after a pairing refresh is dropped for that poll, as before, but kept in memory (up to 200 rows, one hour) and delivered as soon as the agent is exposed (each poll asks the pairing again while one waits). Its id is also persisted in `$HERMES_HOME/bgos_pending_unknown.json` (up to 50 live records, held for one hour; an expired record is remembered for a day so the same row does not start a new hour): the idle carry stops below it, the poll window reaches back to it and an agent bound later starts below it, so a restart before the agent is bound fetches the row again. Known agents' cursors are not held back (rows above it that they already consumed are filtered by their own cursors), held rows do not count toward the backfill storm limit and are never skipped by it, and a record is released when its row is consumed. A row with a live record is always handed to the agent, even if a later row of the same agent moved its cursor past it first. The idle carry is held back only by a row with a live record, so a row that has none (expired, past the 50 record bound, no assistant id) cannot stall the poll. While this process holds a row in memory the poll window is not anchored at it (the process replays the row itself once the agent is bound, for up to an hour); only a record left by an earlier process makes the window reach back to it, until the row is delivered, a fetch that spans its id, with a non-empty well formed body, no longer returns it (the backend dropped it), or the record expires. The idle carry is held back below a row only on the poll that first holds it. After the guard skips a full page of 200 rows, the next poll replays the rows of that page's last id (one per agent) plus any short tail, so a cut sibling row stays reachable. Not covered: a row of an agent not exposed yet that no poll has seen yet is not protected. If every known cursor moves past its id first (a live push to a known agent for a message that also addresses it, or a button tap saving the id of the message that carried the buttons), the row is never fetched, as before this change.

## Safe media fetch, /reload-mcp confirm, revoked pairing (0.32.1)

- **Remote media is fetched safely.** A link an agent emits is checked with Hermes's `tools.url_safety` (`is_safe_url`, `create_ssrf_safe_async_client`, `redirect_target_from_response`; hermes-agent v0.21.7 or later). Private, loopback, link local and metadata addresses are refused, every redirect target is checked, and the body is capped at 25 MiB while streaming. On a Hermes without those helpers, remote media is not fetched at all; local files still work.
- **`/reload-mcp` Approve and Cancel work.** The resolver is `tools.slash_confirm.resolve` and is awaited.
- **A revoked pairing stops polling.** After 30 consecutive 401s over at least a minute the adapter logs one line (`BGOS rejected the pairing token ...`), pauses the 5 second poll and probes every 5 minutes. A good answer resumes it. Re-pair with `hermes-pair-bgos` if it stays paused. The WebSocket reconnect attempts (at most one every 30 seconds) are not paused.

## Approval buttons on new Hermes, one card per request (0.32.2)

- **Buttons are back on hermes-agent v0.21.6 and later.** Those versions hand an approval to the adapter only when `supports_exec_approval_buttons()` is true, and v0.22.6 also passes `request_id` to `send_exec_approval`. The adapter now says it renders buttons and accepts `request_id` plus any argument Hermes adds later (`**kwargs`), so the gateway no longer falls back to the plain text `/approve` prompt.
- **A stale card can never approve the next request.** The card remembers its request id and a tap resolves only that request (`tools.approval.resolve_gateway_approval_card` when the running Hermes has it). A tap on a card whose request already settled answers "Approval expired" and approves nothing; a second tap on a card already answered keeps its answer. A request settling at the same moment as the tap never sends it down the first in first out path, and a card left over from before a gateway restart or an adapter rebuild (its id restarts at 1) never answers the newer card with the same id: a tap must come from the card's own message. On a Hermes that sends no request id, taps resolve first in first out as before.
- **Settled requests are forgotten.** When the running Hermes has `tools.approval.observe_gateway_settle` (v0.22.6 and later; it is not on the published plugin API list, so it is optional) the stored card is dropped as soon as its request settles any other way, and `/status` no longer counts it as pending.

## Agent tags in groups, deleted agents (0.32.3)

- **Another agent's tag wakes you in a group.** In a group or a channel, an agent's `@Name` of another seated agent wakes that agent once to read the message. The row arrives marked `senderType: 'room_agent'` with the author's `senderAssistantId`; HOAI serves it only to a connector its table lists as reading the marker: Hermes reads it from 0.32.3, and the row reaches a Hermes agent once the backend lists Hermes there. The adapter frames it as another agent's words (never the owner's), never runs it as a bridge-local command, never batches it with a person's message or caches it for `/retry`, drops the agent's own row and one whose author cannot be read (before it counts as new activity for the loop guards), and anchors the first real reply to the tag (`reply_to_id`; never a tool progress card, dropped when a person writes or taps in the chat, lapsed after 30 minutes).
- **A tag never cuts into a person's turn.** While a turn runs in the tagged agent's session, the adapter holds another agent's tag and hands it over as a normal message once the turn ends, oldest first, one turn per tag; a person's words still waiting in the text batch, or still being taken by the gateway, go first, and the tag's answer quotes it. A waiting tag never changes what the running turn's answer quotes. At most 10 tags wait for one session; one past that is dropped and logged, and so is a held tag whose agent left the pairing meanwhile. A person's message still interrupts as before. With nothing running, a tag goes in at once. While Hermes is paused (`hermes pause`) or draining, a tag is dropped, also one still held when its turn ends. When the adapter stops, the tags it holds are dropped and logged, and they are not answered after the restart. Without the gateway's session tracking a tag goes in at once.
- **Two agents of one pairing in one group.** Each reply posts as the agent whose turn wrote it, not as the agent whose row arrived last. A turn the gateway starts itself speaks as the agent whose profile it runs in, and a `STATUS:` line is set on the agent that wrote it. The tag a reply answers, a person's running turn, and a turn's streamed edits, tool card and quiet output are kept per agent, and on Hermes v0.23.0 the adapter watches the gateway's own per-profile session key, so a second profile's running turn is seen.
- **An empty agent row never wakes you.** A row with no text and no file is dropped. The server wraps an empty body in its framing too; the adapter reads the body inside it. If the poll sees an agent's row before its text arrives, the backend's later push of the settled text still wakes the agent. Known limit: a poll read more than 5 seconds after the row was written counts as its delivery, so no push comes and the agent does not answer it. The backend's poll needs to wait for the row to settle, as its push does.
- **A deleted agent's route is dropped at once.** On `assistant_unbound` for this pairing the adapter forgets the agent's route and leaves its room.

