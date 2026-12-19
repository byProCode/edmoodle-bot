#!/usr/bin/env python3
"""Install a login pushed from the owner's Chrome (renew extension → local agent → here).

Optional. Runs only as the forced command of the agent's SSH key (renew-recv.sh, see README):
    ssh … <kind>        the value on stdin; kind is okta | moodle | portal

A pushed login replaces the server's own only when the server's one no longer works and the
pushed one does. Otherwise nothing changes. Prints one JSON line:
    {"ok": bool, "kind": str, "action": "kept" | "installed" | "rejected" | "error", "msg": str}
Login values are never printed or logged.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

APP = Path(__file__).resolve().parent
sys.path.insert(0, str(APP))
import paths  # noqa: E402
from i18n import set_language, t  # noqa: E402

LOCK = paths.ROOT / "data/renew.lock"
LOG = paths.ROOT / "data/renew.log"


def _config() -> dict:
    try:
        return json.loads(paths.CONFIG.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _timezone() -> ZoneInfo:
    try:
        return ZoneInfo(_config().get("timezone") or "Asia/Kuala_Lumpur")
    except Exception:
        return ZoneInfo("Asia/Kuala_Lumpur")


TZ = _timezone()
set_language(_config().get("language"))
MAX_BYTES = 16384
KINDS = ("okta", "moodle", "portal")


def log(kind: str, action: str, msg: str) -> None:
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with open(LOG, "a", encoding="utf-8") as fh:
        fh.write(f"{datetime.now(TZ):%Y-%m-%d %H:%M:%S} {kind} {action} {msg}\n")


def notify(text: str) -> None:
    try:
        import monitor
        monitor.telegram_send(text)
    except Exception as exc:
        log("-", "notify-failed", type(exc).__name__)


def result(kind: str, action: str, msg: str = "") -> dict:
    return {"ok": action in ("kept", "installed"), "kind": kind, "action": action, "msg": msg}


def _expiry(info) -> datetime | None:
    try:
        return datetime.fromisoformat(str(info.get("expiresAt")).replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return None


# ---------------------------------------------------------------------------- Okta

def okta(value: str) -> dict:
    import ontrack
    cookie = re.sub(r"\s+", " ", value).strip()
    if cookie.lower().startswith("cookie:"):
        cookie = cookie[7:].strip()
    if cookie.count("=") < 2 or len(cookie) < 40:
        return result("okta", "rejected", "not an Okta cookie header")
    info = ontrack.okta_session(cookie)
    if not info:
        return result("okta", "rejected", "pushed Okta session is signed out")
    target = ontrack.OKTA_COOKIE
    if target.exists():
        try:
            cur = ontrack.okta_session(target.read_text().strip())
        except Exception as exc:  # network trouble: don't replace anything on a guess
            return result("okta", "error", f"checking current session: {type(exc).__name__}")
        # Take the pushed login only when it outlasts the server's own by a clear margin. A fresh
        # Chrome sign-in (a new 12h window) is always taken, so a normal Monash login keeps the
        # server topped up and the student never has to click "renew" by hand; a push of the same
        # session the server already holds is kept (no churn), since their expiries match.
        ce, pe = _expiry(cur) if cur else None, _expiry(info)
        if cur and ce is not None and pe is not None and ce >= pe - timedelta(minutes=10):
            return result("okta", "kept", "server session lasts as long as the pushed one")
    if target.exists():
        shutil.copy2(target, target.with_name("okta.cookie.prev"))
    ontrack._write_secret(target, cookie + "\n")
    lines = [t("🔁 <b>已用 Chrome 里的登录自动续期 Okta</b>", "🔁 <b>Okta renewed from your Chrome sign-in</b>")]
    try:
        until = datetime.fromisoformat(str(info.get("expiresAt")).replace("Z", "+00:00")).astimezone(TZ)
        lines[0] += t(f"（这份会话到 {until:%m/%d %H:%M}）", f" (session until {until:%m/%d %H:%M})")
    except ValueError:
        pass
    try:
        ontrack.renew_from_okta()
        ontrack.access_token(force=True)
        ontrack.api_get("projects")
        lines.append(t("✓ OnTrack 已续期", "✓ OnTrack renewed"))
    except Exception as exc:
        lines.append(t("⚠️ OnTrack 续期失败：", "⚠️ OnTrack renewal failed: ") + type(exc).__name__)
    import extensions
    lines += extensions.okta_renewed()
    notify("\n".join(lines))
    return result("okta", "installed", "; ".join(lines[1:]))


# -------------------------------------------------------------------------- Moodle

def moodle_cli(args: list[str], stdin: str | None = None) -> tuple[int, dict | None]:
    done = subprocess.run(["moodle", *args, "--json"], input=stdin, capture_output=True, text=True, timeout=90)
    try:
        return done.returncode, json.loads(done.stdout)
    except ValueError:
        return done.returncode, None


def moodle(value: str) -> dict:
    m = re.search(r"\b(MoodleSession\w*)=([^;\s'\"\\]+)", value)
    cookie = f"{m.group(1)}={m.group(2)}" if m else value.strip()
    if not re.fullmatch(r"[A-Za-z0-9_]+=[A-Za-z0-9%._-]{16,}", cookie):
        return result("moodle", "rejected", "not a MoodleSession cookie")
    code, status = moodle_cli(["auth", "status"])
    if code == 0 and isinstance(status, dict) and status.get("session_alive") is True:
        return result("moodle", "kept", "server session still alive")
    code, out = moodle_cli(["auth", "login", "--paste"], stdin=cookie + "\n")
    if code != 0:
        return result("moodle", "rejected", "pushed Moodle session did not authenticate")
    code, status = moodle_cli(["auth", "status"])
    if not (isinstance(status, dict) and status.get("session_alive") is True):
        return result("moodle", "error", "saved, but moodle auth status is not alive")
    notify(t("🔁 <b>已用 Chrome 里的登录自动续期 Moodle</b>", "🔁 <b>Moodle renewed from your Chrome sign-in</b>"))
    return result("moodle", "installed", "MoodleSession saved")


# -------------------------------------------------------------------------- Portal

def portal(value: str) -> dict:
    import portal as p
    try:
        data = json.loads(value)
    except ValueError:
        return result("portal", "rejected", "not JSON")
    if not isinstance(data, dict) or not all(isinstance(data.get(k), str) and data.get(k)
                                             for k in ("apiKey", "refreshToken", "uid")):
        return result("portal", "rejected", "missing apiKey / refreshToken / uid")
    current = p.credentials()
    if current:
        try:
            p.id_token(current)
            return result("portal", "kept", "server portal login still works")
        except p.PortalAuthError:
            pass
        except Exception as exc:
            return result("portal", "error", f"checking current login: {type(exc).__name__}")
    if current and current.get("uid") != data["uid"]:
        return result("portal", "rejected", "pushed login belongs to another account")
    try:
        p.id_token(data)  # when Google rotates the token, this already saves the pushed login (rotated)
    except p.PortalAuthError:
        return result("portal", "rejected", "pushed portal login is not valid")
    saved = p.credentials()
    rotated = (saved is not None and saved.get("uid") == data["uid"]
               and saved.get("refreshToken") != (current or {}).get("refreshToken"))
    if not rotated:
        p._save(data)
    notify(t("🔁 <b>已用 Chrome 里的登录自动续期学生门户</b>（考试表）",
             "🔁 <b>Student portal renewed from your Chrome sign-in</b> (exam timetable)"))
    return result("portal", "installed", "portal login saved")


# ---------------------------------------------------------------------------- main

def main() -> int:
    kind = (os.environ.get("RENEW_KIND") or (sys.argv[1] if len(sys.argv) > 1 else "")).strip()
    if kind not in KINDS:
        print(json.dumps(result(kind[:20], "error", "unknown kind")))
        return 0
    value = sys.stdin.buffer.read(MAX_BYTES + 1)
    if len(value) > MAX_BYTES or not value.strip():
        print(json.dumps(result(kind, "rejected", "empty or too large")))
        return 0
    LOCK.parent.mkdir(parents=True, exist_ok=True)
    with open(LOCK, "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            out = {"okta": okta, "moodle": moodle, "portal": portal}[kind](value.decode("utf-8", "replace"))
        except Exception as exc:
            out = result(kind, "error", f"{type(exc).__name__}: {str(exc)[:160]}")
    log(kind, out["action"], out["msg"])
    print(json.dumps(out, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
