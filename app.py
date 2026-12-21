"""AI usage dashboard + Hermes Claude account switcher.

    aiu serve [--port 8787]          run the dashboard (http://127.0.0.1:8787)
    aiu list                         accounts, usage and which one each Hermes profile uses
    aiu use <account> [-p profile]   point Hermes profile(s) at a Claude account
    aiu add claude|chatgpt <label>   add an account and open its sign-in in Terminal
    aiu remove <account>             drop an account from the dashboard (keeps its login folder)
    aiu auto on|off|status [-p profile] [--chatgpt-model M | --no-chatgpt]
                                     auto-switch: rotate through every Claude account on limits,
                                     then fall back to ChatGPT
    aiu agents                       every Hermes agent: model, auto-switch, ChatGPT backup
    aiu agent new <name> [--from A]  create an agent (copying agent A); Claude agents join auto-switch
    aiu agent claude|chatgpt <name>  move an agent to the Claude / ChatGPT subscription
    aiu agent restore <name>         undo the move (back to the model it had before)
    aiu agent auto <name> on|off     auto-switch for one agent
    aiu agent login <name>           sign the agent in to ChatGPT (adds the ChatGPT backup)
    aiu reset <account> [--force]    spend a banked limit reset (ChatGPT; Claude opens claude.ai)
    aiu new-agents on|off            whether new Claude agents join auto-switch by themselves

Runs on the Hermes runtime's Python (see ./aiu). Stdlib + pyyaml only.
"""
import argparse
import json
import os
import re
import shlex
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
HOME = Path.home()
HERMES_ROOT = HOME / ".hermes"
ACCOUNTS_FILE = HERE / "accounts.json"
CLAUDE_ACCOUNTS_DIR = HOME / ".claude-accounts"
CODEX_ACCOUNTS_DIR = HOME / ".codex-accounts"
PLUGIN = "claude-subscription-directsdk-experimental"
SETTING = f"plugins.entries.{PLUGIN}.settings.claude_config_dir"
PY = sys.executable
HERMES_BIN = os.environ.get("HERMES_BIN") or "/Applications/Hermes Agent.app/Contents/Resources/agent-payload/bin/hermes"
CACHE_TTL = 90  # seconds between automatic re-probes of one account
CONFIG_DIR_KEY = "claude-config-dir:"  # how the Claude plugin stores a config-folder login in the credential pool
DEFAULT_CHATGPT_MODEL = "gpt-6.3-astra"
SYNC_EVERY = 60  # seconds between background pool syncs while auto-switch is on

_lock = threading.Lock()
_cache = {}  # account id -> {"at": ts, "data": {...}}


# ---------------------------------------------------------------- accounts registry
def _slug(text):
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-") or "account"


def _norm(path):
    return os.path.normcase(os.path.abspath(os.path.expanduser(str(path)))).rstrip("/")


def load_accounts():
    if not ACCOUNTS_FILE.exists():
        seed = {"accounts": [
            {"id": "claude-main", "label": "Claude (main)", "kind": "claude", "config_dir": "~/.claude"},
            {"id": "chatgpt-main", "label": "ChatGPT", "kind": "chatgpt",
             "source": "hermes:~/.hermes/profiles/developer"},
        ]}
        save_accounts(seed["accounts"])
    return json.loads(ACCOUNTS_FILE.read_text())["accounts"]


def _doc():
    try:
        return json.loads(ACCOUNTS_FILE.read_text())
    except (OSError, ValueError):
        return {"accounts": []}


def _write_doc(doc):
    tmp = ACCOUNTS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(doc, indent=2) + "\n")
    tmp.replace(ACCOUNTS_FILE)


def save_accounts(accounts):
    doc = _doc()
    doc["accounts"] = accounts
    _write_doc(doc)


def auto_settings():
    """``{"profiles": [...], "chatgpt_model": str|None, "added_fallback": {profile: entry}}``"""
    auto = _doc().get("auto") or {}
    auto.setdefault("profiles", [])
    auto.setdefault("chatgpt_model", DEFAULT_CHATGPT_MODEL)
    auto.setdefault("added_fallback", {})
    auto.setdefault("new_agents", True)      # Claude agents that appear later join auto-switch by themselves
    auto.setdefault("opted_out", [])         # agents whose auto-switch you turned off; never re-enrolled
    auto.setdefault("previous_models", {})   # model block an agent had before "Move to Claude" (for undo)
    # agents that existed before ChatGPT-agent enrolment: existing ChatGPT agents are not switched on by themselves
    auto.setdefault("known_agents", None)
    return auto


def save_auto_settings(auto):
    doc = _doc()
    doc["auto"] = auto
    _write_doc(doc)


def find_account(key):
    key_l = key.lower()
    accounts = load_accounts()
    for a in accounts:
        if key_l in (a["id"].lower(), a["label"].lower()):
            return a
    for a in accounts:  # match on the signed-in email from the last probe
        email = ((_cache.get(a["id"]) or {}).get("data") or {}).get("email", "")
        if email and key_l == email.lower():
            return a
    matches = [a for a in accounts if key_l in a["label"].lower() or key_l in a["id"].lower()]
    if len(matches) == 1:
        return matches[0]
    raise SystemExit(f"No single account matches {key!r}. Accounts: " + ", ".join(a["label"] for a in accounts))


# ---------------------------------------------------------------- Hermes profiles
def profile_home(name):
    return HERMES_ROOT if name == "default" else HERMES_ROOT / "profiles" / name


def _auth(name):
    try:
        return json.loads((profile_home(name) / "auth.json").read_text())
    except (OSError, ValueError):
        return {}


def read_pool(name):
    """This profile's pooled Claude logins in priority order, with rotation state. Never returns tokens."""
    now = time.time()
    rows = []
    for e in (_auth(name).get("credential_pool") or {}).get(PLUGIN) or []:
        key = e.get("access_token") or ""
        folder = key[len(CONFIG_DIR_KEY):].strip() if key.startswith(CONFIG_DIR_KEY) else None
        try:
            reset = float(e.get("last_error_reset_at") or 0)
        except (TypeError, ValueError):
            reset = 0.0
        status = e.get("last_status") or "ok"
        benched = status == "exhausted" and (reset == 0 or reset > now)
        rows.append({"id": e.get("id"), "label": e.get("label"), "priority": e.get("priority", 0),
                     "dir": folder, "kind": "config_dir" if folder else "token", "status": status,
                     "benched": benched, "reset_at": reset or None, "signed_out": status == "dead",
                     "error": e.get("last_error_message") or e.get("last_error_reason")})
    rows.sort(key=lambda r: r["priority"])
    current = next((r for r in rows if not r["benched"] and not r["signed_out"]), None)
    for r in rows:
        r["current"] = r is current
    return rows


def has_chatgpt_login(name):
    auth = _auth(name)
    return bool((auth.get("providers") or {}).get("openai-codex") or
                (auth.get("credential_pool") or {}).get("openai-codex"))


def profiles():
    """Every Hermes profile with its model provider and the Claude login folder it uses."""
    out = []
    homes = [("default", HERMES_ROOT)] + sorted(
        (p.name, p) for p in (HERMES_ROOT / "profiles").iterdir() if (p / "config.yaml").exists())
    for name, home in homes:
        try:
            cfg = yaml.safe_load((home / "config.yaml").read_text()) or {}
        except Exception:
            cfg = {}
        model = cfg.get("model") or {}
        settings = (((cfg.get("plugins") or {}).get("entries") or {}).get(PLUGIN) or {}).get("settings") or {}
        configured = (settings.get("claude_config_dir") or "").strip()
        pool = read_pool(name)
        pooled = len(pool)
        auto = auto_settings()
        out.append({
            "opted_out": name in auto["opted_out"],
            "can_restore": name in auto["previous_models"],
            "auto": name in auto["profiles"],
            "pool": pool,
            # every Claude login benched: Hermes is on its fallback chain
            "exhausted": bool(pool) and not any(x["current"] for x in pool),
            "fallback": cfg.get("fallback_providers") or [],
            "has_chatgpt": has_chatgpt_login(name),
            "name": name,
            "provider": model.get("provider") or "",
            "model": model.get("default") or "",
            "uses_claude": model.get("provider") == PLUGIN,
            "uses_chatgpt": model.get("provider") == "openai-codex",
            "claude_config_dir": configured or "~/.claude",
            "explicit": bool(configured),
            "pooled_logins": pooled,
        })
    return out


def hermes(profile, *args, check=True):
    """Run the Hermes CLI against one profile; (ok, output)."""
    res = subprocess.run([HERMES_BIN, "-p", profile, *args], capture_output=True, text=True, timeout=90,
                         stdin=subprocess.DEVNULL)
    out = (res.stdout + res.stderr).strip()
    if check and res.returncode != 0:
        raise RuntimeError(f"hermes -p {profile} {args[0]} {args[1] if len(args) > 1 else ''} failed: {out[-300:]}")
    return res.returncode == 0, out


def hermes_config_set(profile, key, value):
    hermes(profile, "config", "set", key, value)


def use_account(account_key, profile_names=None):
    """Make an account the one Hermes uses. In auto-switch profiles it moves to the top of the rotation
    (Hermes falls through the rest in dashboard order); elsewhere it becomes the profile's only login."""
    acct = find_account(account_key)
    if acct["kind"] != "claude":
        raise SystemExit(f"{acct['label']} is a ChatGPT account; Hermes switching is for Claude accounts.")
    all_profiles = profiles()
    if not profile_names:
        profile_names = [p["name"] for p in all_profiles if p["uses_claude"]]
    known = {p["name"]: p for p in all_profiles}
    for name in profile_names:
        if name not in known:
            raise SystemExit(f"Unknown Hermes profile {name!r}")
    # Dashboard order is the rotation order: put this account first among the Claude accounts.
    accounts = load_accounts()
    accounts.sort(key=lambda a: 0 if a["id"] == acct["id"] else 1)
    save_accounts(accounts)
    auto = auto_settings()
    changed, warnings = [], []
    for name in profile_names:
        hermes_config_set(name, SETTING, acct["config_dir"])  # also the login used if the pool is ever emptied
        if name in auto["profiles"]:
            r = sync_pool(name)
            warnings += r["notes"]
            mine = _norm(acct["config_dir"])
            row = next((x for x in read_pool(name) if x["dir"] and _norm(x["dir"]) == mine), None)
            if row and row["benched"]:
                warnings.append(f"{name}: {acct['label']} is at its limit, so Hermes keeps using the next account "
                                "until it resets.")
        elif known[name]["pooled_logins"]:
            warnings.append(f"{name}: has {known[name]['pooled_logins']} Claude login(s) in its credential pool, "
                            "which take precedence. Turn auto-switch on for it, or remove them with "
                            f"`hermes -p {name} auth remove {PLUGIN} <label>`.")
        changed.append(name)
    return {"account": acct["label"], "config_dir": acct["config_dir"], "profiles": changed, "warnings": warnings}


# ---------------------------------------------------------------- auto-switch (Hermes credential pool)
# One pool change at a time: the background sync must never re-add rows that auto_off is removing.
_sync_lock = threading.RLock()


def _locked(fn):
    def wrapper(*args, **kwargs):
        with _sync_lock:
            return fn(*args, **kwargs)
    wrapper.__name__, wrapper.__doc__ = fn.__name__, fn.__doc__
    return wrapper
_last_sync = {"at": 0.0}


def _managed(folder):
    """Pool rows this tool may remove: the default login and the folders it creates."""
    n = _norm(folder)
    return n == _norm(HOME / ".claude") or n.startswith(_norm(CLAUDE_ACCOUNTS_DIR) + "/")


def _usable(acct):
    """Signed in, as far as the last probe knows (an account never probed yet is skipped until it is)."""
    u = (_cache.get(acct["id"]) or {}).get("data") or {}
    return bool(u.get("signed_in"))


def _windows_open(acct):
    u = (_cache.get(acct["id"]) or {}).get("data") or {}
    used = [w.get("percent") for w in u.get("windows") or [] if w.get("scope") != "model"]
    return bool(u.get("ok")) and bool(used) and all(p is not None and p < 100 for p in used)


def sync_pool(name):
    """Make the profile's Claude pool match the dashboard: every signed-in Claude account, in dashboard order.
    Hermes (fill_first) then stays on the first usable one and moves down the list on a plan limit."""
    notes = []
    if any(a["kind"] == "claude" and a["id"] not in _cache for a in load_accounts()):
        usage()  # a fresh process (the CLI) has not probed yet; never sync on unknown sign-in state
    with _sync_lock:
        if name not in auto_settings()["profiles"]:
            return {"profile": name, "notes": []}  # turned off while this sync waited for the lock
        claude = [a for a in load_accounts() if a["kind"] == "claude"]
        wanted = [a for a in claude if _usable(a)]
        want_dirs = [_norm(a["config_dir"]) for a in wanted]
        pool = read_pool(name)
        have = {_norm(r["dir"]): r for r in pool if r["dir"]}
        # 1. drop rows for accounts removed from the dashboard (only folders this tool manages)
        for d, r in have.items():
            if d not in want_dirs and _managed(d) and not any(_norm(a["config_dir"]) == d for a in claude):
                hermes(name, "auth", "remove", PLUGIN, r["id"], check=False)
        # 2. add accounts that are missing
        for a, d in zip(wanted, want_dirs):
            if d in have:
                continue
            ok, out = hermes(name, "auth", "add", PLUGIN, "--api-key", d, "--label", a["label"], check=False)
            if not ok or "Not added" in out:
                reason = next((ln for ln in out.splitlines() if "Not added" in ln), out.splitlines()[-1] if out else "")
                notes.append(f"{name}: could not add {a['label']}: {reason.strip()[:200]}")
        # 3. put the pool in dashboard order
        pool = read_pool(name)
        order = {d: i for i, d in enumerate(want_dirs)}
        ranked = sorted((r for r in pool if r["dir"] and _norm(r["dir"]) in order), key=lambda r: order[_norm(r["dir"])])
        if [r["id"] for r in ranked] != [r["id"] for r in pool if r in ranked]:
            for i, r in enumerate(ranked):
                hermes(name, "auth", "priority", PLUGIN, r["id"], str(i), check=False)
        # 4. a login Hermes benched whose limits have since reopened (early reset, reset credit) rejoins now
        for r in read_pool(name):
            acct = next((a for a in claude if r["dir"] and _norm(a["config_dir"]) == _norm(r["dir"])), None)
            if r["benched"] and acct and _windows_open(acct):
                hermes(name, "auth", "reset", PLUGIN, r["id"], check=False)
        _last_sync["at"] = time.time()
    return {"profile": name, "notes": notes}


def _set_fallback(name, entry):
    """Append ``entry`` to the agent's fallback chain unless that provider is already in it."""
    import yaml as _y
    cfg = _y.safe_load((profile_home(name) / "config.yaml").read_text()) or {}
    chain = list(cfg.get("fallback_providers") or [])
    if any((e or {}).get("provider") == entry["provider"] for e in chain):
        return None
    hermes_config_set(name, "fallback_providers", json.dumps(chain + [entry]))
    return entry


def _claude_model():
    src = next((p for p in profiles() if p["uses_claude"]), None)
    return (src or {}).get("model") or CLAUDE_MODEL_FALLBACK["default"]


def _ensure_backup(name, prof, auto, notes):
    """The other subscription as the agent's backup: ChatGPT behind a Claude agent (needs a ChatGPT login),
    Claude (with every Claude account) behind a ChatGPT agent. Drops a backup this tool added that now
    points at the agent's own provider (after a move)."""
    primary = prof["provider"]
    mine = auto["added_fallback"].get(name)
    if mine and mine.get("provider") == primary:
        _clear_fallback(name, mine)
        auto["added_fallback"].pop(name, None)
    if prof["uses_claude"]:
        if not auto["chatgpt_model"]:
            return
        if not prof["has_chatgpt"]:
            notes.append(f"{name}: no ChatGPT login, so no ChatGPT backup. Use “Add ChatGPT backup” "
                         f"(or `aiu agent login {name}`).")
            return
        entry = {"provider": "openai-codex", "model": auto["chatgpt_model"]}
    elif prof["uses_chatgpt"]:
        entry = {"provider": PLUGIN, "model": _claude_model(), "base_url": f"process://{PLUGIN}"}
    else:
        return
    added = _set_fallback(name, entry)
    if added:
        auto["added_fallback"][name] = added


def _clear_fallback(name, entry):
    import yaml as _y
    cfg = _y.safe_load((profile_home(name) / "config.yaml").read_text()) or {}
    chain = [e for e in (cfg.get("fallback_providers") or []) if e != entry]
    hermes_config_set(name, "fallback_providers", json.dumps(chain))


def auto_on(profile_names=None, chatgpt_model=DEFAULT_CHATGPT_MODEL):
    with _sync_lock:
        return _auto_on(profile_names, chatgpt_model)


def auto_off(profile_names=None):
    with _sync_lock:
        return _auto_off(profile_names)


def _auto_on(profile_names=None, chatgpt_model=DEFAULT_CHATGPT_MODEL):
    all_profiles = {p["name"]: p for p in profiles()}
    names = profile_names or [n for n, p in all_profiles.items() if p["uses_claude"] or p["uses_chatgpt"]]
    usage()  # know which accounts are signed in before filling the pools
    auto = auto_settings()
    auto["chatgpt_model"] = chatgpt_model
    notes = []
    for name in names:
        if name not in all_profiles:
            raise SystemExit(f"Unknown Hermes profile {name!r}")
        if name not in auto["profiles"]:
            auto["profiles"].append(name)
        auto["opted_out"] = [n for n in auto["opted_out"] if n != name]
        save_auto_settings(auto)
        notes += sync_pool(name)["notes"]
        _ensure_backup(name, all_profiles[name], auto, notes)
        save_auto_settings(auto)
    return {"profiles": names, "notes": notes}


def _auto_off(profile_names=None):
    auto = auto_settings()
    names = profile_names or list(auto["profiles"])
    claude = [a for a in load_accounts() if a["kind"] == "claude"]
    for name in names:
        pool = read_pool(name)
        current = next((r for r in pool if r["current"]), None)
        for r in pool:
            if r["dir"] and _managed(r["dir"]):
                hermes(name, "auth", "remove", PLUGIN, r["id"], check=False)
        # Stay on whichever account Hermes was using, as the profile's single login.
        if current and current["dir"]:
            hermes_config_set(name, SETTING, current["dir"].replace(str(HOME), "~", 1))
        elif claude:
            hermes_config_set(name, SETTING, claude[0]["config_dir"])
        added = auto["added_fallback"].pop(name, None)
        if added:
            _clear_fallback(name, added)
        if name in auto["profiles"]:
            auto["profiles"].remove(name)
        if name not in auto["opted_out"]:
            auto["opted_out"].append(name)  # you turned it off: new-agent enrolment leaves it alone
        save_auto_settings(auto)
    return {"profiles": names}


@_locked
def enroll_agents():
    """Housekeeping for agents: forget deleted ones, put new Claude agents on auto-switch (unless you opted them
    out), and give auto-switch agents their ChatGPT fallback once they have a ChatGPT login."""
    auto = auto_settings()
    profs = {p["name"]: p for p in profiles()}
    # Forget deleted agents everywhere, so a new agent that reuses a name starts fresh.
    gone = {n for n in auto["profiles"] + auto["opted_out"] + list(auto["previous_models"]) if n not in profs}
    if gone:
        auto["profiles"] = [n for n in auto["profiles"] if n in profs]
        auto["opted_out"] = [n for n in auto["opted_out"] if n in profs]
        for n in gone:
            auto["added_fallback"].pop(n, None)
            auto["previous_models"].pop(n, None)
        save_auto_settings(auto)
    if auto["known_agents"] is None:
        auto["known_agents"] = sorted(profs)
        save_auto_settings(auto)
    known = set(auto["known_agents"])
    if auto["new_agents"]:
        # Any Claude agent you have not opted out; ChatGPT agents only when they are new.
        new = [n for n, p in profs.items() if (p["uses_claude"] or (p["uses_chatgpt"] and n not in known))
               and n not in auto["profiles"] and n not in auto["opted_out"]]
        if new:
            print(f"auto-switch: enrolling new agent(s) {', '.join(new)}", flush=True)
            auto_on(new, auto["chatgpt_model"])
            auto = auto_settings()
    profs = {p["name"]: p for p in profiles()}
    for n in auto["profiles"]:
        if n in profs:
            _ensure_backup(n, profs[n], auto, [])  # e.g. a ChatGPT login added since
    auto["known_agents"] = sorted(profs)
    save_auto_settings(auto)


def background_sync():
    """Every minute: enrol new agents, pick up newly signed-in accounts and reopened limits."""
    while True:
        try:
            enroll_agents()
            names = auto_settings()["profiles"]
            if names:
                usage()
                for name in names:
                    sync_pool(name)
        except Exception as exc:  # keep the loop alive
            print(f"auto-switch sync failed: {type(exc).__name__}: {exc}", flush=True)
        time.sleep(SYNC_EVERY)


# ---------------------------------------------------------------- agents (Hermes profiles)
AGENT_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")
CLAUDE_MODEL_FALLBACK = {"default": "claude-opus-5-5[1m]", "provider": PLUGIN, "base_url": f"process://{PLUGIN}"}


def _model_block(name):
    cfg = yaml.safe_load((profile_home(name) / "config.yaml").read_text()) or {}
    return dict(cfg.get("model") or {})


def set_agent_auto(name, enabled):
    with _sync_lock:
        return _set_agent_auto(name, enabled)


def _set_agent_auto(name, enabled):
    if name not in {p["name"] for p in profiles()}:
        raise SystemExit(f"Unknown agent {name!r}")
    auto = auto_settings()
    if enabled:
        auto["opted_out"] = [n for n in auto["opted_out"] if n != name]
        save_auto_settings(auto)
        return auto_on([name], auto["chatgpt_model"])
    if name not in auto["opted_out"]:
        auto["opted_out"].append(name)
    save_auto_settings(auto)
    return auto_off([name])


CHATGPT_MODEL_FALLBACK = {"provider": "openai-codex", "base_url": "https://chatgpt.com/backend-api/codex",
                          "api_mode": "codex_responses"}


@_locked
def move_agent(name, target):
    """Point an agent at the Claude or ChatGPT subscription, copying the model block your other agents on it use.
    The model it had first is kept for “Undo move”. Auto-switch agents get the other subscription as backup."""
    if target not in ("claude", "chatgpt"):
        raise SystemExit("target is claude or chatgpt")
    profs = {p["name"]: p for p in profiles()}
    if name not in profs:
        raise SystemExit(f"Unknown agent {name!r}")
    prof = profs[name]
    if prof["uses_claude" if target == "claude" else "uses_chatgpt"]:
        return {"agent": name, "already": True, "notes": []}
    auto = auto_settings()
    if target == "claude":
        source = next((n for n, p in profs.items() if p["uses_claude"]), None)
        block = _model_block(source) if source else dict(CLAUDE_MODEL_FALLBACK)
    else:
        source = next((n for n, p in profs.items() if p["uses_chatgpt"]), None)
        block = _model_block(source) if source else dict(CHATGPT_MODEL_FALLBACK, default=auto["chatgpt_model"] or DEFAULT_CHATGPT_MODEL)
    if name not in auto["previous_models"]:  # undo goes back to the original, not the last hop
        auto["previous_models"][name] = _model_block(name)
        save_auto_settings(auto)
    for key in ("provider", "default", "base_url", "api_mode"):
        if block.get(key):
            hermes_config_set(name, f"model.{key}", str(block[key]))
        else:
            hermes(name, "config", "unset", f"model.{key}", check=False)
    claude = [a for a in load_accounts() if a["kind"] == "claude"]
    if claude and not prof["pooled_logins"]:
        hermes_config_set(name, SETTING, claude[0]["config_dir"])
    notes = []
    if target == "chatgpt" and not prof["has_chatgpt"]:
        chatgpt_signin(name)
        notes.append(f"{name} has no ChatGPT login yet: finish the sign-in in the Terminal window that opened.")
    auto = auto_settings()
    if name in auto["profiles"]:
        _ensure_backup(name, {p["name"]: p for p in profiles()}[name], auto, notes)
        save_auto_settings(auto)
    elif auto["new_agents"] and name not in auto["opted_out"]:
        notes += _auto_on([name], auto["chatgpt_model"])["notes"]
    return {"agent": name, "model": block.get("default"), "notes": notes}


def move_to_claude(name):
    return move_agent(name, "claude")


@_locked
def restore_model(name):
    """Undo "Move to Claude": put back the model the agent had before, and take it off auto-switch."""
    auto = auto_settings()
    old = auto["previous_models"].get(name)
    if not old:
        raise SystemExit(f"No earlier model saved for {name!r}")
    if name in auto["profiles"]:
        auto_off([name])
        auto = auto_settings()
    for key in ("provider", "default", "base_url", "api_mode"):
        if old.get(key):
            hermes_config_set(name, f"model.{key}", str(old[key]))
        else:
            hermes(name, "config", "unset", f"model.{key}", check=False)
    auto["previous_models"].pop(name, None)
    auto["opted_out"] = [n for n in auto["opted_out"] if n != name]
    save_auto_settings(auto)
    return {"agent": name, "model": old.get("default")}


@_locked
def create_agent(name, clone_from=None):
    """`hermes profile create` (copying config, SOUL and skills from another agent); Claude agents join auto-switch."""
    name = (name or "").strip().lower()
    if not AGENT_NAME.match(name):
        raise SystemExit("Agent names are lowercase letters, digits, - or _ (e.g. research-bot).")
    profs = {p["name"]: p for p in profiles()}
    if name in profs:
        raise SystemExit(f"An agent named {name!r} already exists.")
    args = ["profile", "create", name]
    if clone_from:
        if clone_from not in profs:
            raise SystemExit(f"Unknown agent {clone_from!r}")
        args += ["--clone-from", clone_from]
    res = subprocess.run([HERMES_BIN, *args], capture_output=True, text=True, timeout=180, stdin=subprocess.DEVNULL)
    if res.returncode != 0:
        raise RuntimeError(f"hermes profile create failed: {(res.stdout + res.stderr).strip()[-300:]}")
    result = {"agent": name, "notes": [], "auto": False}
    auto = auto_settings()
    if {p["name"]: p for p in profiles()}.get(name, {}).get("uses_claude") and auto["new_agents"]:
        result["notes"] = auto_on([name], auto["chatgpt_model"])["notes"]
        result["auto"] = True
    return result


def chatgpt_signin(name):
    """Open Terminal on `hermes -p <agent> auth add openai-codex`; the next sync adds the ChatGPT fallback."""
    open_terminal(f"{shlex.quote(HERMES_BIN)} -p {shlex.quote(name)} auth add openai-codex")
    return {"agent": name}


def set_new_agents(enabled):
    auto = auto_settings()
    auto["new_agents"] = bool(enabled)
    save_auto_settings(auto)
    return {"new_agents": auto["new_agents"]}


# ---------------------------------------------------------------- usage probes
def _probe(acct):
    arg = acct["config_dir"] if acct["kind"] == "claude" else acct["source"]
    try:
        res = subprocess.run([PY, str(HERE / "probe.py"), acct["kind"], os.path.expanduser(arg)],
                             capture_output=True, text=True, timeout=60)
        data = json.loads(res.stdout.strip().splitlines()[-1])
    except subprocess.TimeoutExpired:
        data = {"ok": False, "error": "Usage check timed out", "windows": [], "details": []}
    except Exception as exc:
        data = {"ok": False, "error": f"Probe failed ({type(exc).__name__})", "windows": [], "details": []}
    data["checked_at"] = time.time()
    return data


def usage(force=False, only=None):
    accounts = load_accounts()
    now = time.time()
    todo = [a for a in accounts if (only is None or a["id"] == only) and
            (force or a["id"] not in _cache or now - _cache[a["id"]]["at"] > CACHE_TTL)]
    if todo:
        with ThreadPoolExecutor(max_workers=6) as pool:
            for a, data in zip(todo, pool.map(_probe, todo)):
                with _lock:
                    _cache[a["id"]] = {"at": time.time(), "data": data}
    return {a["id"]: (_cache.get(a["id"]) or {}).get("data") for a in accounts}


def state(force=False, only=None):
    accounts = load_accounts()
    data = usage(force=force, only=only)
    profs = profiles()
    rows = []
    for a in accounts:
        row = dict(a)
        row["usage"] = data.get(a["id"])
        if a["kind"] == "claude":
            mine = _norm(a["config_dir"])
            row["active_in"], row["rotation"] = [], {}
            for p in profs:
                if not p["uses_claude"]:
                    continue
                pooled = [r for r in p["pool"] if r["dir"]]
                if p["pooled_logins"]:
                    r = next((r for r in pooled if _norm(r["dir"]) == mine), None)
                    if r:
                        row["rotation"][p["name"]] = {"position": pooled.index(r) + 1, "of": len(pooled),
                                                      "current": r["current"], "benched": r["benched"],
                                                      "signed_out": r["signed_out"], "reset_at": r["reset_at"]}
                        if r["current"]:
                            row["active_in"].append(p["name"])
                elif _norm(p["claude_config_dir"]) == mine:
                    row["active_in"].append(p["name"])
        rows.append(row)
    auto = auto_settings()
    return {"accounts": rows, "profiles": profs, "generated_at": time.time(),
            "auto": {"profiles": auto["profiles"], "chatgpt_model": auto["chatgpt_model"],
                     "new_agents": auto["new_agents"]}}


# ---------------------------------------------------------------- add / sign in
def open_terminal(command):
    script = f'tell application "Terminal"\n activate\n do script {json.dumps(command)}\nend tell'
    subprocess.run(["osascript", "-e", script], check=True, capture_output=True, timeout=20)


def sign_in_command(acct):
    if acct["kind"] == "claude":
        d = _norm(acct["config_dir"])
        prefix = "" if d == _norm(HOME / ".claude") else f"CLAUDE_CONFIG_DIR={shlex.quote(d)} "
        return f"{prefix}claude auth login"
    kind, _, where = acct["source"].partition(":")
    if kind == "codex":
        return f"CODEX_HOME={shlex.quote(os.path.expanduser(where))} codex login"
    prof = Path(os.path.expanduser(where)).name if "profiles" in where else "default"
    return f"{shlex.quote(HERMES_BIN)} -p {prof} auth add openai-codex"


def add_account(kind, label, sign_in=True):
    accounts = load_accounts()
    base = _slug(label)
    ids = {a["id"] for a in accounts}
    acct_id, n = f"{kind}-{base}", 2
    while acct_id in ids:
        acct_id, n = f"{kind}-{base}-{n}", n + 1
    if kind == "claude":
        folder = CLAUDE_ACCOUNTS_DIR / acct_id.removeprefix("claude-")
        folder.mkdir(parents=True, exist_ok=True)
        os.chmod(folder, 0o700)
        acct = {"id": acct_id, "label": label, "kind": "claude", "config_dir": str(folder).replace(str(HOME), "~", 1)}
    elif kind == "chatgpt":
        folder = CODEX_ACCOUNTS_DIR / acct_id.removeprefix("chatgpt-")
        folder.mkdir(parents=True, exist_ok=True)
        os.chmod(folder, 0o700)
        acct = {"id": acct_id, "label": label, "kind": "chatgpt",
                "source": "codex:" + str(folder).replace(str(HOME), "~", 1)}
    else:
        raise SystemExit("kind must be claude or chatgpt")
    accounts.append(acct)
    save_accounts(accounts)
    if sign_in:
        open_terminal(sign_in_command(acct))
    return acct


def remove_account(key):
    acct = find_account(key)
    save_accounts([a for a in load_accounts() if a["id"] != acct["id"]])
    _cache.pop(acct["id"], None)
    if acct["kind"] == "claude":
        for name in auto_settings()["profiles"]:
            sync_pool(name)  # takes it out of Hermes' rotation too
    return acct


def rename_account(key, label):
    acct = find_account(key)
    accounts = load_accounts()
    for a in accounts:
        if a["id"] == acct["id"]:
            a["label"] = label
    save_accounts(accounts)
    return acct


# ---------------------------------------------------------------- limit resets
CLAUDE_USAGE_URL = "https://claude.ai/settings/usage"


def redeem_reset(account_key, force=False):
    """Spend one banked limit reset. ChatGPT: Hermes' own redeemer (it refuses, unless forced, while no window is
    used up: a reset restores the whole 5-hour + weekly allowance). Claude: neither Claude Code nor Hermes can
    redeem one, so this hands back Claude's usage page."""
    acct = find_account(account_key)
    if acct["kind"] == "claude":
        return {"status": "open", "url": CLAUDE_USAGE_URL,
                "message": "Claude resets are redeemed on claude.ai. Opening your usage settings."}
    res = subprocess.run([PY, "-I", str(HERE / "probe.py"), "redeem", os.path.expanduser(acct["source"])]
                         + (["force"] if force else []), capture_output=True, text=True, timeout=60)
    try:
        out = json.loads(res.stdout.strip().splitlines()[-1])
    except Exception:
        out = {"status": "unavailable", "message": "The reset request failed"}
    if out.get("redeemed"):
        # Hermes may have benched this ChatGPT login on its limit: put it back in every agent's rotation now.
        for p in profiles():
            if p["has_chatgpt"]:
                hermes(p["name"], "auth", "reset", "openai-codex", check=False)
        usage(force=True, only=acct["id"])
    return out


# ---------------------------------------------------------------- HTTP server
class Handler(BaseHTTPRequestHandler):
    server_version = "aiu/1"

    def log_message(self, fmt, *args):  # quiet
        pass

    def _host_ok(self):
        host = (self.headers.get("Host") or "").split(":")[0]
        return host in ("127.0.0.1", "localhost")

    def _send(self, code, body, ctype="application/json"):
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        if not self._host_ok():
            return self._send(403, {"error": "bad host"})
        path, _, query = self.path.partition("?")
        if path in ("/", "/index.html"):
            return self._send(200, (HERE / "index.html").read_bytes(), "text/html; charset=utf-8")
        if path == "/api/state":
            return self._send(200, state(force="refresh=1" in query))
        return self._send(404, {"error": "not found"})

    def do_POST(self):
        # Local-only, and a custom header + JSON body: a web page elsewhere cannot forge this without a CORS preflight we never answer.
        origin = self.headers.get("Origin")
        if not self._host_ok() or self.headers.get("X-AIU") != "1" or (
                origin and not re.match(r"^http://(127\.0\.0\.1|localhost):\d+$", origin)):
            return self._send(403, {"error": "forbidden"})
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
            path = self.path
            if path == "/api/use":
                result = use_account(body["account"], body.get("profiles") or None)
            elif path == "/api/add":
                result = add_account(body["kind"], body["label"].strip())
            elif path == "/api/signin":
                acct = find_account(body["account"])
                open_terminal(sign_in_command(acct))
                result = {"ok": True}
            elif path == "/api/remove":
                result = remove_account(body["account"])
            elif path == "/api/rename":
                result = rename_account(body["account"], body["label"].strip())
            elif path == "/api/refresh":
                usage(force=True, only=body.get("account"))
                for name in auto_settings()["profiles"]:
                    sync_pool(name)
                result = {"ok": True}
            elif path == "/api/agent/auto":
                result = set_agent_auto(body["agent"], bool(body.get("enabled")))
            elif path == "/api/agent/claude":
                result = move_agent(body["agent"], "claude")
            elif path == "/api/agent/move":
                result = move_agent(body["agent"], body["to"])
            elif path == "/api/reset":
                result = redeem_reset(body["account"], bool(body.get("force")))
            elif path == "/api/agent/restore":
                result = restore_model(body["agent"])
            elif path == "/api/agent/create":
                result = create_agent(body["agent"], body.get("clone_from") or None)
            elif path == "/api/agent/chatgpt":
                result = chatgpt_signin(body["agent"])
            elif path == "/api/settings":
                result = set_new_agents(body.get("new_agents"))
            elif path == "/api/auto":
                names = body.get("profiles") or None
                if body.get("enabled"):
                    result = auto_on(names, body.get("chatgpt_model", auto_settings()["chatgpt_model"]) or None)
                else:
                    result = auto_off(names)
            else:
                return self._send(404, {"error": "not found"})
            return self._send(200, {"ok": True, "result": result})
        except SystemExit as exc:
            return self._send(400, {"error": str(exc)})
        except Exception as exc:
            return self._send(500, {"error": f"{type(exc).__name__}: {exc}"[:400]})


def serve(port):
    httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print(f"AI usage dashboard on http://127.0.0.1:{port}", flush=True)
    threading.Thread(target=usage, daemon=True).start()  # warm the cache
    threading.Thread(target=background_sync, daemon=True).start()
    httpd.serve_forever()


# ---------------------------------------------------------------- CLI
def _bar(pct, width=20):
    pct = max(0.0, min(100.0, pct or 0.0))
    fill = round(pct / 100 * width)
    return "█" * fill + "░" * (width - fill)


def cli_list(force):
    st = state(force=force)
    for a in st["accounts"]:
        u = a.get("usage") or {}
        who = u.get("email") or ""
        tag = f"  ◀ in use by {', '.join(a['active_in'])}" if a.get("active_in") else ""
        for prof, r in (a.get("rotation") or {}).items():
            if r["benched"]:
                when = time.strftime("%a %H:%M", time.localtime(r["reset_at"])) if r["reset_at"] else "cooldown"
                tag += f"  [{prof}: #{r['position']} paused until {when}]"
            elif r["signed_out"]:
                tag += f"  [{prof}: #{r['position']} signed out]"
            elif not r["current"]:
                tag += f"  [{prof}: #{r['position']} of {r['of']}]"
        print(f"\n{a['label']}  [{a['kind']}]  {who}  {u.get('plan') or ''}{tag}")
        print(f"  id: {a['id']}")
        if u.get("error"):
            print(f"  ⚠ {u['error']}")
        for w in u.get("windows") or []:
            print(f"  {w['label']:<22} {_bar(w['percent'])} {w['percent'] or 0:5.1f}%  resets {w['resets_at'] or '—'}")
        for d in u.get("details") or []:
            print(f"  · {d}")
    print("\nHermes profiles on Claude:")
    for p in st["profiles"]:
        if not p["uses_claude"]:
            continue
        if p["auto"]:
            fb = ", ".join(f"{e.get('provider')}/{e.get('model')}" for e in p["fallback"]) or "none"
            state_ = "ALL CLAUDE ACCOUNTS AT LIMIT, on fallback" if p["exhausted"] else \
                next((f"on {r['label']}" for r in p["pool"] if r["current"]), "")
            print(f"  {p['name']:<20} auto-switch ON across {p['pooled_logins']} accounts, {state_}; then: {fb}")
        else:
            warn = f"  (⚠ {p['pooled_logins']} pooled login(s) override this)" if p["pooled_logins"] else ""
            print(f"  {p['name']:<20} {p['claude_config_dir']}{warn}")


def cli_agents():
    auto = auto_settings()
    print(f"New Claude/ChatGPT agents join auto-switch: {'yes' if auto['new_agents'] else 'no'}\n")
    for p in profiles():
        if p["uses_claude"]:
            cur = next((r["label"] for r in p["pool"] if r["current"]), None)
            what = ("ALL CLAUDE AT LIMIT → fallback" if p["exhausted"] else f"on {cur}") if p["auto"] else f"on {p['claude_config_dir']}"
            gpt = "ChatGPT backup ✓" if any(e.get("provider") == "openai-codex" for e in p["fallback"]) else \
                ("no ChatGPT backup (aiu agent login " + p["name"] + ")")
            mode = "auto-switch ON " if p["auto"] else "auto-switch off"
            print(f"  {p['name']:<22} Claude  {mode}  {what}  · {gpt}")
        elif p["uses_chatgpt"]:
            claude_b = any(e.get("provider") == PLUGIN for e in p["fallback"])
            mode = "auto-switch ON " if p["auto"] else "auto-switch off"
            print(f"  {p['name']:<22} ChatGPT {mode}  {p['model']}  · {'Claude backup ✓' if claude_b else 'no Claude backup'}")
        else:
            print(f"  {p['name']:<22} {p['provider'] or '?'} · {p['model'][-40:]}   (aiu agent claude|chatgpt {p['name']})")


def main():
    ap = argparse.ArgumentParser(prog="aiu", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve"); s.add_argument("--port", type=int, default=int(os.environ.get("AIU_PORT", 8787)))
    s = sub.add_parser("list"); s.add_argument("--cached", action="store_true")
    s = sub.add_parser("use"); s.add_argument("account"); s.add_argument("-p", "--profile", action="append")
    s = sub.add_parser("add"); s.add_argument("kind", choices=["claude", "chatgpt"]); s.add_argument("label")
    s.add_argument("--no-sign-in", action="store_true")
    s = sub.add_parser("signin"); s.add_argument("account")
    s = sub.add_parser("remove"); s.add_argument("account")
    s = sub.add_parser("json")
    sub.add_parser("agents")
    s = sub.add_parser("reset"); s.add_argument("account"); s.add_argument("--force", action="store_true")
    s = sub.add_parser("agent"); s.add_argument("action", choices=["new", "claude", "chatgpt", "restore", "auto", "login"])
    s.add_argument("name"); s.add_argument("value", nargs="?", choices=["on", "off"])
    s.add_argument("--from", dest="clone_from")
    s = sub.add_parser("new-agents"); s.add_argument("value", choices=["on", "off"])
    s = sub.add_parser("auto"); s.add_argument("mode", choices=["on", "off", "status"])
    s.add_argument("-p", "--profile", action="append")
    s.add_argument("--chatgpt-model", default=DEFAULT_CHATGPT_MODEL)
    s.add_argument("--no-chatgpt", action="store_true")
    args = ap.parse_args()
    if args.cmd == "serve":
        serve(args.port)
    elif args.cmd == "list":
        cli_list(force=not args.cached)
    elif args.cmd == "reset":
        out = redeem_reset(args.account, args.force)
        print(out.get("message") or out.get("status"))
        if out.get("status") == "open":
            subprocess.run(["open", out["url"]])
    elif args.cmd == "agents":
        cli_agents()
    elif args.cmd == "new-agents":
        set_new_agents(args.value == "on")
        print(f"New Claude agents {'join' if args.value == 'on' else 'do not join'} auto-switch automatically.")
    elif args.cmd == "agent":
        if args.action == "new":
            r = create_agent(args.name, args.clone_from)
            print(f"Created agent {r['agent']}" + (f" (copied from {args.clone_from})" if args.clone_from else "") + ".")
        elif args.action in ("claude", "chatgpt"):
            r = move_agent(args.name, args.action)
            what = "Claude" if args.action == "claude" else "ChatGPT"
            print(f"{args.name} is already on {what}." if r.get("already") else f"{args.name} now runs on {what} ({r['model']}).")
        elif args.action == "restore":
            r = restore_model(args.name)
            print(f"{args.name} is back on {r['model']}.")
        elif args.action == "auto":
            if not args.value:
                raise SystemExit("aiu agent auto <name> on|off")
            r = set_agent_auto(args.name, args.value == "on")
            print(f"Auto-switch {args.value} for {args.name}.")
        elif args.action == "login":
            chatgpt_signin(args.name)
            print("Finish the ChatGPT sign-in in Terminal; the backup is added within a minute (or run `aiu agents`).")
        for n in (r or {}).get("notes", []) if args.action != "login" else []:
            print("⚠ " + n)
        if args.action != "login":
            enroll_agents()
            cli_agents()
    elif args.cmd == "auto":
        if args.mode == "on":
            r = auto_on(args.profile, None if args.no_chatgpt else args.chatgpt_model)
            print(f"Auto-switch on for {', '.join(r['profiles'])}.")
            for n in r["notes"]:
                print("⚠ " + n)
        elif args.mode == "off":
            r = auto_off(args.profile)
            print(f"Auto-switch off for {', '.join(r['profiles']) or 'no profiles'}.")
        for p in profiles():
            if p["name"] in auto_settings()["profiles"] or (args.profile and p["name"] in args.profile):
                print(f"\n{p['name']}: auto-switch {'ON' if p['auto'] else 'off'}")
                for i, r in enumerate(p["pool"], 1):
                    st = "IN USE" if r["current"] else "signed out" if r["signed_out"] else \
                        ("paused until " + time.strftime("%a %H:%M", time.localtime(r["reset_at"])) if r["benched"] and r["reset_at"]
                         else "paused" if r["benched"] else "ready")
                    print(f"  #{i} {r['label']:<28} {st}")
                for e in p["fallback"]:
                    print(f"  then → {e.get('provider')} / {e.get('model')}")
    elif args.cmd == "json":
        print(json.dumps(state(force=True), indent=2, default=str))
    elif args.cmd == "use":
        r = use_account(args.account, args.profile)
        print(f"Hermes profile(s) {', '.join(r['profiles'])} now use {r['account']} ({r['config_dir']}). "
              "Takes effect on the next request; no restart needed.")
        for w in r["warnings"]:
            print("⚠ " + w)
    elif args.cmd == "add":
        a = add_account(args.kind, args.label, sign_in=not args.no_sign_in)
        print(f"Added {a['label']} ({a['id']}). " + ("Finish signing in in the Terminal window that opened." if not args.no_sign_in else ""))
    elif args.cmd == "signin":
        open_terminal(sign_in_command(find_account(args.account)))
    elif args.cmd == "remove":
        a = remove_account(args.account)
        print(f"Removed {a['label']} from the dashboard (its login folder was kept).")


if __name__ == "__main__":
    main()