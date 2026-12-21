"""AI usage dashboard + Hermes Claude account switcher.

    aiu serve [--port 8787]          run the dashboard (http://127.0.0.1:8787)
    aiu list                         accounts, usage and which one each Hermes profile uses
    aiu use <account> [-p profile]   point Hermes profile(s) at a Claude account
    aiu add claude|chatgpt <label>   add an account and open its sign-in in Terminal
    aiu remove <account>             drop an account from the dashboard (keeps its login folder)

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


def save_accounts(accounts):
    tmp = ACCOUNTS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps({"accounts": accounts}, indent=2) + "\n")
    tmp.replace(ACCOUNTS_FILE)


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
        pooled = 0
        try:
            auth = json.loads((home / "auth.json").read_text())
            pooled = len((auth.get("credential_pool") or {}).get(PLUGIN) or [])
        except Exception:
            pass
        out.append({
            "name": name,
            "provider": model.get("provider") or "",
            "model": model.get("default") or "",
            "uses_claude": model.get("provider") == PLUGIN,
            "claude_config_dir": configured or "~/.claude",
            "explicit": bool(configured),
            "pooled_logins": pooled,
        })
    return out


def hermes_config_set(profile, key, value):
    cmd = [HERMES_BIN, "-p", profile, "config", "set", key, value]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    if res.returncode != 0:
        raise RuntimeError(f"hermes -p {profile} config set failed: {(res.stderr or res.stdout).strip()[:300]}")


def use_account(account_key, profile_names=None):
    acct = find_account(account_key)
    if acct["kind"] != "claude":
        raise SystemExit(f"{acct['label']} is a ChatGPT account; Hermes switching is for Claude accounts.")
    all_profiles = profiles()
    if not profile_names:
        profile_names = [p["name"] for p in all_profiles if p["uses_claude"]]
    known = {p["name"]: p for p in all_profiles}
    changed, warnings = [], []
    for name in profile_names:
        if name not in known:
            raise SystemExit(f"Unknown Hermes profile {name!r}")
        hermes_config_set(name, SETTING, acct["config_dir"])
        changed.append(name)
        if known[name]["pooled_logins"]:
            warnings.append(f"{name}: has {known[name]['pooled_logins']} Claude login(s) in its credential pool, "
                            "which take precedence over this setting. Remove them with "
                            f"`hermes -p {name} auth remove {PLUGIN} <label>` for switching to apply.")
    return {"account": acct["label"], "config_dir": acct["config_dir"], "profiles": changed, "warnings": warnings}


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
            row["active_in"] = [p["name"] for p in profs
                                if p["uses_claude"] and _norm(p["claude_config_dir"]) == _norm(a["config_dir"])]
        rows.append(row)
    return {"accounts": rows, "profiles": profs, "generated_at": time.time()}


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
                result = {"ok": True}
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
        if p["uses_claude"]:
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
    args = ap.parse_args()
    if args.cmd == "serve":
        serve(args.port)
    elif args.cmd == "list":
        cli_list(force=not args.cached)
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
