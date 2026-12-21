# AI Usage Dashboard

Monitor usage limits across several **Claude** and **ChatGPT** subscription accounts, and switch which Claude account [Hermes Agent](https://hermes-agent.nousresearch.com) uses, from a local web dashboard, a CLI, or a macOS menu-bar quick panel.

- **Usage at a glance**: 5-hour session and weekly limits per account, reset countdowns, plan, extra-usage status.
- **One-click account switching** for Hermes profiles running the `claude-subscription-directsdk-experimental` provider. Takes effect on the next request, no restart.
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

## How switching works

`aiu use` runs `hermes -p <profile> config set plugins.entries.claude-subscription-directsdk-experimental.settings.claude_config_dir <folder>` for each selected profile. If a profile has Claude logins in its Hermes **credential pool**, those take precedence over this setting, and the dashboard warns you.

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
