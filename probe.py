"""Usage probes, one account per process (run with the Hermes runtime's Python).

    probe.py claude  <config_dir>
    probe.py chatgpt hermes:<hermes_home>     # the openai-codex login Hermes holds for that profile
    probe.py chatgpt codex:<codex_home>       # a Codex CLI login folder (auth.json)
    probe.py redeem  <source> [force]         # spend one banked ChatGPT limit reset (Hermes' `/usage reset`)

Prints one JSON object. Never prints tokens. No model inference is sent: Claude limits come
from Claude Code's own zero-inference `get_usage` control request, ChatGPT limits from the
Codex usage endpoint.
"""
import json
import os
import sys
from datetime import datetime, timezone

PLUGINS = os.path.expanduser("~/.hermes/plugins")
CLAUDE_PLUGIN = "claude-subscription-directsdk-experimental"


def _num(v):
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _window(label, percent, resets_at, scope="account"):
    return {"label": label, "percent": _num(percent), "resets_at": resets_at, "scope": scope}


def _claude_windows(p):
    windows = []
    limits = [e for e in (p.get("limits") or []) if isinstance(e, dict)]
    labels = {"session": "5-hour session", "weekly_all": "Weekly (all models)"}
    for e in limits:
        kind = e.get("kind")
        model = ((e.get("scope") or {}).get("model") or {}) if isinstance(e.get("scope"), dict) else {}
        name = model.get("display_name") if isinstance(model, dict) else None
        if name:
            # Model-scoped limits that are inactive and empty are noise.
            if not e.get("is_active") and not _num(e.get("percent")):
                continue
            windows.append(_window(f"{name} weekly", e.get("percent"), e.get("resets_at"), "model"))
        else:
            windows.append(_window(labels.get(kind, str(kind)), e.get("percent"), e.get("resets_at")))
    have = {w["label"] for w in windows}
    # five_hour is only reported once a session window is open; show it as 0% otherwise.
    fh = p.get("five_hour")
    if "5-hour session" not in have:
        if isinstance(fh, dict):
            windows.insert(0, _window("5-hour session", fh.get("utilization"), fh.get("resets_at")))
        else:
            windows.insert(0, _window("5-hour session", 0, None))
    if not limits:
        for key, label, scope in (("seven_day", "Weekly (all models)", "account"),
                                  ("seven_day_opus", "Opus weekly", "model"),
                                  ("seven_day_sonnet", "Sonnet weekly", "model")):
            w = p.get(key)
            if isinstance(w, dict):
                windows.append(_window(label, w.get("utilization"), w.get("resets_at"), scope))
    details = []
    extra = p.get("extra_usage") if isinstance(p.get("extra_usage"), dict) else None
    if extra is not None:
        if extra.get("is_enabled"):
            used, cap = _num(extra.get("used_credits")), _num(extra.get("monthly_limit"))
            cur = extra.get("currency") or "USD"
            details.append(f"Extra usage on: {used or 0:.2f}" + (f" / {cap:.2f}" if cap else "") + f" {cur}")
        else:
            details.append("Extra usage: off")
    rows = ((p.get("seven_day_breakdown") or {}).get("rows") or []) if isinstance(p.get("seven_day_breakdown"), dict) else []
    shares = [f"{r.get('display_name') or r.get('key')} {round(_num(r.get('percent')) or 0)}%" for r in rows if isinstance(r, dict)]
    if shares:
        details.append("This week by surface: " + ", ".join(shares))
    return windows, details


def probe_claude(config_dir):
    import importlib
    sys.path.insert(0, PLUGINS)
    ds = importlib.import_module(f"{CLAUDE_PLUGIN}.directsdk_setup")
    lp = importlib.import_module(f"{CLAUDE_PLUGIN}.login_pool")
    path = os.path.abspath(os.path.expanduser(config_dir))
    out = {"ok": False, "signed_in": False, "email": "", "plan": "", "windows": [], "details": [], "error": None}
    if not os.path.isdir(path):
        out["error"] = f"Login folder {path} does not exist"
        return out
    login = ("config_dir", path)
    status = lp.login_status(login, timeout=20)
    out.update(signed_in=bool(status.get("logged_in")), email=status.get("email") or "", plan=status.get("plan") or "")
    if not status.get("known"):
        out["error"] = status.get("detail") or "Could not check the login"
        return out
    if not status.get("logged_in"):
        out["error"] = status.get("detail") or "Signed out. Use Sign in."
        return out
    limits, reason = ds.fetch_usage(login=login, timeout=25)
    if limits is None:
        out["error"] = reason or "Claude Code returned no plan limits"
        return out
    out["windows"], out["details"] = _claude_windows(limits)
    out["ok"] = True
    return out


def _codex_payload_to_out(payload, out):
    rl = payload.get("rate_limit") or {}
    by_seconds = {18000: "5-hour session", 604800: "Weekly"}
    for key, fallback in (("primary_window", "5-hour session"), ("secondary_window", "Weekly")):
        w = rl.get(key)
        if not isinstance(w, dict) or w.get("used_percent") is None:
            continue
        secs = w.get("limit_window_seconds")
        label = by_seconds.get(int(secs), fallback) if _num(secs) else fallback
        reset = w.get("reset_at")
        if _num(reset):
            reset = datetime.fromtimestamp(float(reset), timezone.utc).isoformat()
        out["windows"].append(_window(label, w.get("used_percent"), reset))
    for extra in payload.get("additional_rate_limits") or []:
        if not isinstance(extra, dict):
            continue
        name = extra.get("limit_name") or extra.get("metered_feature") or "Model limit"
        erl = extra.get("rate_limit") or {}
        for key in ("primary_window", "secondary_window"):
            w = erl.get(key)
            if isinstance(w, dict) and w.get("used_percent") is not None:
                reset = w.get("reset_at")
                if _num(reset):
                    reset = datetime.fromtimestamp(float(reset), timezone.utc).isoformat()
                out["windows"].append(_window(f"{name}", w.get("used_percent"), reset, "model"))
    credits = payload.get("credits") or {}
    if credits.get("has_credits") and _num(credits.get("balance")) is not None:
        out["details"].append(f"Credits balance: ${float(credits['balance']):.2f}")
    banked = ((payload.get("rate_limit_reset_credits") or {}).get("available_count"))
    out["resets_available"] = int(banked) if _num(banked) else 0
    if out["resets_available"]:
        out["details"].append(f"Banked limit resets: {out['resets_available']}")
    if rl.get("limit_reached"):
        out["details"].append("Limit reached")
    plan = payload.get("plan_type")
    out["plan"] = str(plan).replace("_", " ").title() if plan else ""
    if payload.get("email"):
        out["email"] = payload["email"]
    out["ok"] = True


def probe_chatgpt(source):
    out = {"ok": False, "signed_in": False, "email": "", "plan": "", "windows": [], "details": [], "error": None}
    kind, _, where = source.partition(":")
    where = os.path.expanduser(where)
    if kind == "hermes":
        os.environ["HERMES_HOME"] = where
        from agent.account_usage import _fetch_codex_account_usage_read_only  # noqa: F401 (ensures module)
        import agent.account_usage as au
        token, base, account_id = au._resolve_codex_usage_credentials(None, None)
        url = au._codex_backend_urls(base)[0]
        payload = au._get_json(url, au._codex_headers(token, account_id), timeout=15.0)
    elif kind == "codex":
        from agent.account_usage import _codex_headers, _get_json
        try:
            auth = json.load(open(os.path.join(where, "auth.json")))
        except OSError:
            out["error"] = f"No Codex login in {where}"
            return out
        tokens = auth.get("tokens") or {}
        if not tokens.get("access_token"):
            out["error"] = "That Codex folder has no ChatGPT login"
            return out
        payload = _get_json("https://chatgpt.com/backend-api/wham/usage",
                            _codex_headers(tokens["access_token"], tokens.get("account_id")), timeout=15.0)
    else:
        out["error"] = f"Unknown ChatGPT source {source!r}"
        return out
    out["signed_in"] = True
    _codex_payload_to_out(payload, out)
    return out


def redeem(source, force):
    """One banked reset through Hermes' own redeemer: it refuses (unless force) when no window is used up,
    because a reset restores the whole 5-hour + weekly allowance."""
    kind, _, where = source.partition(":")
    where = os.path.expanduser(where)
    api_key = None
    if kind == "hermes":
        os.environ["HERMES_HOME"] = where
    elif kind == "codex":
        tokens = (json.load(open(os.path.join(where, "auth.json"))).get("tokens") or {})
        api_key = tokens.get("access_token")
        if not api_key:
            return {"status": "unavailable", "message": "That Codex folder has no ChatGPT login"}
    else:
        return {"status": "unavailable", "message": f"Unknown ChatGPT source {source!r}"}
    from agent.account_usage import redeem_codex_reset_credit
    res = redeem_codex_reset_credit(api_key=api_key, force=force)
    return {"status": res.status, "message": res.message, "redeemed": res.redeemed,
            "available_count": res.available_count, "windows_reset": res.windows_reset}


def main():
    kind, arg = sys.argv[1], sys.argv[2]
    if kind == "redeem":
        try:
            print(json.dumps(redeem(arg, len(sys.argv) > 3 and sys.argv[3] == "force")))
        except Exception as exc:
            print(json.dumps({"status": "unavailable", "message": f"{type(exc).__name__}"}))
        return
    try:
        out = probe_claude(arg) if kind == "claude" else probe_chatgpt(arg)
    except Exception as exc:  # report the class + status only; never a token
        msg = type(exc).__name__
        resp = getattr(exc, "response", None)
        if resp is not None and getattr(resp, "status_code", None):
            msg += f": HTTP {resp.status_code}"
            if resp.status_code == 401:
                msg += " (login expired; sign in again)"
        out = {"ok": False, "signed_in": False, "email": "", "plan": "", "windows": [], "details": [], "error": msg}
    print(json.dumps(out))


if __name__ == "__main__":
    main()
