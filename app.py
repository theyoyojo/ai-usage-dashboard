"""AI usage dashboard + Hermes Claude account switcher.

    aiu serve [--port 8787]          run the dashboard (http://127.0.0.1:8787)
    aiu list                         accounts, usage and which one each Hermes profile uses
    aiu use <account> [-p profile]   point Hermes profile(s) at a Claude account
    aiu add claude|chatgpt <label>   add an account and open its sign-in in Terminal
    aiu remove <account>             drop an account from the dashboard (keeps its login folder)
    aiu auto on|off|status [-p profile] [--chatgpt-model M | --no-chatgpt]
                                     auto-switch: rotate through every Claude account on limits,
                                     then fall back to ChatGPT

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
            "auto": name in auto["profiles"],
            "pool": pool,
            "fallback": cfg.get("fallback_providers") or [],
            "has_chatgpt": has_chatgpt_login(name),
            "name": name,
            "provider": model.get("provider") or "",
            "model": model.get("default") or "",
            "uses_claude": model.get("provider") == PLUGIN,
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
_sync_lock = threading.Lock()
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


def _set_fallback(name, model):
    """Append ChatGPT to the profile's fallback chain (used once every Claude login is benched)."""
    import yaml as _y
    cfg = _y.safe_load((profile_home(name) / "config.yaml").read_text()) or {}
    chain = list(cfg.get("fallback_providers") or [])
    if any((e or {}).get("provider") == "openai-codex" for e in chain):
        return None
    entry = {"provider": "openai-codex", "model": model}
    hermes_config_set(name, "fallback_providers", json.dumps(chain + [entry]))
    return entry


def _clear_fallback(name, entry):
    import yaml as _y
    cfg = _y.safe_load((profile_home(name) / "config.yaml").read_text()) or {}
    chain = [e for e in (cfg.get("fallback_providers") or []) if e != entry]
    hermes_config_set(name, "fallback_providers", json.dumps(chain))


def auto_on(profile_names=None, chatgpt_model=DEFAULT_CHATGPT_MODEL):
    all_profiles = {p["name"]: p for p in profiles()}
    names = profile_names or [n for n, p in all_profiles.items() if p["uses_claude"]]
    usage()  # know which accounts are signed in before filling the pools
    auto = auto_settings()
    auto["chatgpt_model"] = chatgpt_model
    notes = []
    for name in names:
        if name not in all_profiles:
            raise SystemExit(f"Unknown Hermes profile {name!r}")
        if name not in auto["profiles"]:
            auto["profiles"].append(name)
        save_auto_settings(auto)
        notes += sync_pool(name)["notes"]
        if chatgpt_model:
            if not all_profiles[name]["has_chatgpt"]:
                notes.append(f"{name}: no ChatGPT login, so no ChatGPT fallback. Add one with "
                             f"`hermes -p {name} auth add openai-codex`, then turn auto-switch on again.")
            else:
                added = _set_fallback(name, chatgpt_model)
                if added:
                    auto["added_fallback"][name] = added
        save_auto_settings(auto)
    return {"profiles": names, "notes": notes}


def auto_off(profile_names=None):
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
        save_auto_settings(auto)
    return {"profiles": names}


def background_sync():
    """While auto-switch is on: pick up newly signed-in accounts and reopened limits."""
    while True:
        time.sleep(SYNC_EVERY)
        try:
            names = auto_settings()["profiles"]
            if names:
                usage()
                for name in names:
                    sync_pool(name)
        except Exception as exc:  # keep the loop alive; report on the next state read
            print(f"auto-switch sync failed: {type(exc).__name__}: {exc}", flush=True)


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
    for p in profs:  # every Claude login benched: Hermes is on its fallback chain
        p["exhausted"] = bool(p["pooled_logins"]) and not any(r["current"] for r in p["pool"])
    auto = auto_settings()
    return {"accounts": rows, "profiles": profs, "generated_at": time.time(),
            "auto": {"profiles": auto["profiles"], "chatgpt_model": auto["chatgpt_model"]}}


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
    s = sub.add_parser("auto"); s.add_argument("mode", choices=["on", "off", "status"])
    s.add_argument("-p", "--profile", action="append")
    s.add_argument("--chatgpt-model", default=DEFAULT_CHATGPT_MODEL)
    s.add_argument("--no-chatgpt", action="store_true")
    args = ap.parse_args()
    if args.cmd == "serve":
        serve(args.port)
    elif args.cmd == "list":
        cli_list(force=not args.cached)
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
