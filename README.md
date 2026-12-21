# AI Usage Dashboard

Monitor usage limits across several **Claude** and **ChatGPT** subscription accounts, and switch which Claude account [Hermes Agent](https://hermes-agent.nousresearch.com) uses, from a local web dashboard, a CLI, or a macOS menu-bar quick panel.

- **Usage at a glance**: 5-hour session and weekly limits per account, reset countdowns, plan, extra-usage status.
- **One-click account switching** for Hermes profiles running the `claude-subscription-directsdk-experimental` provider. Takes effect on the next request, no restart.
- **Auto-switch**: when a Claude account hits its 5-hour or weekly limit, Hermes moves to the next one, and after the last one to ChatGPT, so you keep going until every account is used up.
- **Add any number of accounts.** Each Claude/ChatGPT login lives in its own folder (`~/.claude-accounts/<name>`, `~/.codex-accounts/<name>`), so existing logins are untouched.
- **Zero quota cost.** Claude limits come from Claude Code's own `get_usage` control request (no inference). ChatGPT limits come from the Codex usage endpoint.
- **Tokens never leave their stores.** Probes run in a subprocess per account and print only usage numbers.

## Requirements

- macOS with [Hermes Agent](https://hermes-agent.nousresearch.com) installed (the dashboard runs on its bundled Python and uses its Codex helpers and the Claude subscription plugin).
- Claude Code CLI (`claude`) for Claude accounts; Codex CLI (`codex`) for extra ChatGPT accounts.
- Swift 5.9+ (Xcode or Command Line Tools) for the menu-bar panel.

## Install

```sh
git clone https://github.com/theyoyojo/ai-usage-dashboard ~/ai-usage-dashboard
ln -s ~/ai-usage-dashboard/aiu ~/.local/bin/aiu      # optional: CLI on PATH
cd ~/ai-usage-dashboard/panel-app && ./build.sh      # optional: menu-bar app → ~/Applications/AI Usage.app
```

The panel app expects the repo at `~/ai-usage-dashboard`.

## Use

### Menu-bar quick panel

Open **AI Usage** (add it to Login Items to keep it around). It starts the dashboard server for you.

| | |
|---|---|
| `⌃⌥U` | open / close the panel from anywhere |
| Menu-bar gauge | click to toggle; right-click for full dashboard, refresh, quit. Shows the fullest limit of the Claude account Hermes is on (orange ≥ 70%, red ≥ 90%). |
| `Esc` / `⌘W` / click away | close |
| `⌘R` | refresh usage |

### Web dashboard

```sh
aiu serve            # http://127.0.0.1:8787
```

### CLI

```sh
aiu list                              # usage + which account each Hermes profile uses
aiu use "Claude – work"               # switch Hermes (label, id or email); -p <profile> to target one profile
aiu add claude "Claude – work"        # new login folder + Terminal sign-in
aiu add chatgpt "ChatGPT – personal"
aiu signin <account> | aiu remove <account>
```

Accounts are stored in `accounts.json` (git-ignored). On first run it is seeded with your default `~/.claude` login and the ChatGPT login Hermes holds.

## Auto-switch

```sh
aiu auto on                 # every Hermes profile on Claude; or -p <profile>
aiu auto status             # rotation order, what is in use, what is paused until when
aiu auto off                # back to a single account (the one in use)
```

or flip **Auto-switch** on the dashboard / panel.

It loads every signed-in Claude account into each profile's Hermes [credential pool](https://hermes-agent.nousresearch.com/docs/user-guide/features/credential-pools), in dashboard order. Hermes stays on the first account (`fill_first`, so the prompt cache stays warm) and, when Claude refuses a request for a plan limit, pauses that account until its reset and sends the next request to the next one. **Use first** moves an account to the top. Once every Claude account is paused, the profile's `fallback_providers` take over. Auto-switch adds `openai-codex` (ChatGPT) there if the profile has a ChatGPT login (`hermes -p <profile> auth add openai-codex`).

While it is on, the server re-syncs every minute: newly signed-in accounts join the rotation, removed ones leave it, and an account whose limits reopen early (per its live usage) goes back in rotation right away. The menu-bar icon shows **GPT** while a profile is on the ChatGPT fallback.

> Rotating several subscriptions to get past per-account limits may conflict with Anthropic's or OpenAI's terms. Use it with accounts you're entitled to use this way.

## How switching works

Without auto-switch, `aiu use` runs `hermes -p <profile> config set plugins.entries.claude-subscription-directsdk-experimental.settings.claude_config_dir <folder>` for each selected profile. With auto-switch on, it moves the account to the top of the pool instead (`hermes auth priority`).

## Security

The server binds to `127.0.0.1` only. It rejects requests with a foreign `Host`, and state-changing requests must carry an `X-AIU` header and a local `Origin`, so other web pages can't drive it.

## Layout

| Path | What |
|---|---|
| `app.py` | server, account registry, Hermes switching, CLI |
| `probe.py` | per-account usage probe (Claude / ChatGPT) |
| `index.html` | dashboard UI (compact mode with `?panel=1`) |
| `aiu` | launcher on the Hermes runtime Python |
| `panel-app/` | macOS menu-bar app built on [PanelKit](https://github.com/beamshyft/panel-kit) |
