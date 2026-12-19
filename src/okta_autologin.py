#!/usr/bin/env python3
"""Optional: keep the server signed in to Monash by itself, with okta-auth (no browser, no Mac).

OFF unless you set it up. It needs your Okta username, password and TOTP secret stored on the server
(secrets/okta-auth.env, mode 600, written by scripts/okta-auth-setup.sh). Anyone who can read that
file can sign in as you, so only turn this on for a server you alone control. See the README.

Runs from a systemd timer every 20 minutes:
    okta_autologin.py            sign in only when needed (Okta about to expire, or Moodle signed out)
    okta_autologin.py --force    sign in now (setup test)
    okta_autologin.py --status   print what it would do, sign in to nothing

The credentials file is parsed here, never sourced by a shell, and its values are never printed or logged.

One full sign-in (password + TOTP) gives both a fresh Okta session (12 h) and a Moodle session.
The Okta session then renews OnTrack the same way /okta or a Chrome push does. While Okta is still
alive, a signed-out Moodle is renewed from that session (no password, no code), and so is a
signed-out student portal (exam timetable): its own Okta sign-in, then a Firebase login.

Never retries a rejected password or code: that stops everything until the credentials file changes,
so Okta can't lock the account. Other failures wait an hour before the next try.
"""

from __future__ import annotations

import argparse
import asyncio
import fcntl
import json
import os
import stat
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

APP = Path(__file__).resolve().parent
sys.path.insert(0, str(APP))
import paths  # noqa: E402
from i18n import t  # noqa: E402

CREDS = paths.SECRETS / "okta-auth.env"
DEVICE_TOKEN = paths.SECRETS / "okta-device-token"
STATE = paths.ROOT / "data/okta-autologin.json"
LOCK = paths.ROOT / "data/renew.lock"  # same lock as renew_recv: never race a Chrome push
RENEW_BEFORE = timedelta(minutes=90)  # Okta's session can't be extended past 12 h: start a new one before it ends
BACKOFF = 3600  # after a failure that isn't a rejected credential
PORTAL_EVERY = 3600  # the portal check costs two requests: once an hour, like the monitor's exam check
TOTP_STEP = 30  # never send the same one-time code twice: Okta rejects a reused code
STOP_CODES = ("credentials_rejected", "passcode_rejected", "mfa_unsupported")


def moodle_login_url() -> str:
    import renew_recv
    base = str((renew_recv._config().get("moodle") or {}).get("base_url") or "https://learning.monash.edu").rstrip("/")
    return f"{base}/login/index.php"


def okta_host() -> str:
    import ontrack
    return ontrack.OKTA_HOST


# ---------------------------------------------------------------------------- files

def read_creds(path: Path | None = None) -> dict[str, str]:
    path = path or CREDS
    st = path.stat()
    if st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) & 0o077:
        raise PermissionError(f"{path.name} must be owned by this user and mode 600")
    out = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip()
    missing = [k for k in ("OKTA_USERNAME", "OKTA_PASSWORD", "OKTA_TOTP_SECRET") if not out.get(k)]
    if missing:
        raise ValueError(f"{path.name} is missing {', '.join(missing)}")
    return out


def write_secret(path: Path, text: str) -> None:
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(text)
    os.replace(tmp, path)


def load_state(path: Path | None = None) -> dict:
    path = path or STATE
    try:
        st = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return st if isinstance(st, dict) else {}


def save_state(st: dict, path: Path | None = None) -> None:
    path = path or STATE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(st))


def log(action: str, msg: str) -> None:
    import renew_recv
    renew_recv.log("auto", action, msg)


def notify(text: str) -> None:
    import renew_recv
    renew_recv.notify(text)


# ---------------------------------------------------------------------------- state of the logins

def okta_expiry(cookie_header: str | None):
    """When the stored Okta session ends; None when there is none or it is signed out."""
    import ontrack
    if not cookie_header:
        return None
    info = ontrack.okta_session(cookie_header)
    if not info:
        return None
    try:
        until = datetime.fromisoformat(str(info.get("expiresAt")).replace("Z", "+00:00"))
    except ValueError:
        return None
    return until if until.tzinfo else until.replace(tzinfo=timezone.utc)


def moodle_alive() -> bool:
    import renew_recv
    code, status = renew_recv.moodle_cli(["auth", "status"])
    return code == 0 and isinstance(status, dict) and status.get("session_alive") is True


def portal_alive() -> bool | None:
    """True / False for the saved portal login; None when the portal can't be reached (decide nothing)."""
    import portal
    cred = portal.credentials()
    if not cred:
        return False
    try:
        portal.fetch_events(cred)
        return True
    except portal.PortalAuthError:
        return False
    except Exception:
        return None


def renew_portal(st: dict, okta_header: str | None) -> str | None:
    """Sign the portal in from the live Okta session when it is signed out. Returns a report line or None.

    Checks at most once an hour (and not at all while backing off after a failed renewal)."""
    import portal
    now = time.time()
    if not okta_header or now - st.get("portal_failed_at", 0) < BACKOFF:
        return None
    if now - st.get("portal_checked_at", 0) < PORTAL_EVERY:
        return None
    alive = portal_alive()
    if alive is None:  # portal unreachable: ask again next run
        return None
    st["portal_checked_at"] = now
    if alive:
        return None
    try:
        portal.renew_from_okta(okta_header)
        portal.fetch_events()
    except Exception as exc:
        code = type(exc).__name__
        st["portal_failed_at"] = time.time()
        log("failed", f"portal: {code}: {str(exc)[:120]}")
        if st.get("portal_error") != code:
            st["portal_error"] = code
            notify(t(f"⚠️ 服务器自动登录学生门户没成功：<code>{code}</code>，一小时后再试",
                     f"⚠️ The server could not sign in to the student portal: <code>{code}</code>. Trying again in an hour"))
        return None
    for k in ("portal_failed_at", "portal_error"):
        st.pop(k, None)
    line = t("学生门户 ✓", "Student portal ✓")
    log("installed", "portal: ok")
    return line


def plan(now: datetime, okta_until, moodle_ok: bool) -> str:
    """'full' = password + code, 'moodle' = Moodle from the live Okta session, 'none'."""
    if okta_until is None or okta_until - now <= RENEW_BEFORE:
        return "full"
    return "none" if moodle_ok else "moodle"


def blocked(st: dict, creds_mtime: float, now: float) -> str | None:
    """Why no sign-in may be tried now, or None."""
    if st.get("stopped") and st.get("creds_mtime") == creds_mtime:
        return f"stopped after {st['stopped']}: fix the credentials (rerun scripts/okta-auth-setup.sh)"
    if st.get("failed_at") and now - st["failed_at"] < BACKOFF and st.get("creds_mtime") == creds_mtime:
        return "waiting an hour after the last failure"
    return None


# ---------------------------------------------------------------------------- sign-in

def header_of(cookies) -> str:
    return "; ".join(f"{c.name}={c.value}" for c in cookies)


def okta_cookies_of(header: str):
    from okta_auth import Cookie
    out = []
    for part in header.split(";"):
        if "=" in part:
            k, v = part.strip().split("=", 1)
            out.append(Cookie(name=k, value=v, domain=okta_host()))
    return out


def sign_in(creds: dict | None, okta_header: str | None):
    """Sign in to Moodle: with the live Okta session when given (no MFA), else with password + TOTP."""
    from okta_auth import sign_in as _sign_in
    dt = DEVICE_TOKEN.read_text().strip() if DEVICE_TOKEN.exists() else None
    kw = dict(url=moodle_login_url(), device_token=dt)
    if okta_header:
        kw["okta_session"] = okta_cookies_of(okta_header)
    if creds:
        kw.update(username=creds["OKTA_USERNAME"], password=creds["OKTA_PASSWORD"],
                  totp_secret=creds["OKTA_TOTP_SECRET"].replace(" ", "").upper())
    try:
        res = asyncio.run(_sign_in(**kw))
    except Exception as exc:
        if getattr(exc, "device_token", None):
            write_secret(DEVICE_TOKEN, exc.device_token + "\n")
        raise
    if res.device_token:
        write_secret(DEVICE_TOKEN, res.device_token + "\n")
    return res


def install(res, full: bool) -> list[str]:
    """Put the new sessions where the rest of the bot reads them. Returns report lines."""
    import ontrack
    import renew_recv
    lines = []
    if full:
        host = okta_host()
        okta = header_of([c for c in res.okta_session if c.domain.lstrip(".") == host])
        until = okta_expiry(okta)
        if until is None:
            raise RuntimeError(f"signed in, but no live Okta session for {host} (IdP was {res.idp_host})")
        if ontrack.OKTA_COOKIE.exists():
            os.replace(ontrack.OKTA_COOKIE, ontrack.OKTA_COOKIE.with_name("okta.cookie.prev"))
        ontrack._write_secret(ontrack.OKTA_COOKIE, okta + "\n")
        when = f"{until.astimezone(renew_recv.TZ):%m/%d %H:%M}"
        lines.append(t(f"Okta 到 {when}", f"Okta until {when}"))
        try:
            ontrack.renew_from_okta()
            ontrack.access_token(force=True)
            ontrack.api_get("projects")
            lines.append("OnTrack ✓")
        except Exception as exc:
            lines.append(f"OnTrack ✗ {type(exc).__name__}")
        import extensions
        lines += extensions.okta_renewed()
    moodle = [c for c in res.cookies if c.name.startswith("MoodleSession")]
    if moodle:
        code, _ = renew_recv.moodle_cli(["auth", "login", "--paste"], stdin=f"{moodle[0].name}={moodle[0].value}\n")
        lines.append("Moodle ✓" if code == 0 and moodle_alive() else t("Moodle ✗ 没被接受", "Moodle ✗ not accepted"))
    else:
        lines.append(t("Moodle ✗ 没拿到会话", "Moodle ✗ no session cookie"))
    return lines


STOP_REASON = {
    "credentials_rejected": ("账号或密码不对", "wrong username or password"),
    "passcode_rejected": ("验证码不对：TOTP 密钥有误或服务器时间不准", "wrong code: the TOTP secret is wrong or the server clock is off"),
    "mfa_unsupported": ("Okta 要求的验证方式不是 TOTP", "Okta asked for a factor other than TOTP"),
}


# ---------------------------------------------------------------------------- main

def run(force: bool = False, dry: bool = False) -> int:
    import ontrack
    now = datetime.now(timezone.utc)
    try:
        creds_mtime = CREDS.stat().st_mtime
    except FileNotFoundError:
        print("no credentials file: run scripts/okta-auth-setup.sh (or leave this off)")
        return 0
    st = load_state()
    okta_header = ontrack.OKTA_COOKIE.read_text().strip() if ontrack.OKTA_COOKIE.exists() else None
    try:
        until = okta_expiry(okta_header)
        moodle_ok = moodle_alive()
    except Exception as exc:  # Okta / Moodle unreachable: decide nothing on a guess
        log("error", f"checking logins: {type(exc).__name__}")
        return 1
    what = "full" if force else plan(now, until, moodle_ok)
    why_not = None if force else blocked(st, creds_mtime, time.time())
    if dry:  # reads nothing from the portal: its check would rotate and save the token
        import portal
        print(json.dumps({"okta_until": until.isoformat() if until else None, "moodle_alive": moodle_ok,
                          "portal_saved": portal.credentials() is not None,
                          "portal_error": st.get("portal_error"), "plan": what, "blocked": why_not},
                         ensure_ascii=False))
        return 0
    if what == "none" or why_not:
        if until is not None:  # Okta alive: a signed-out portal can still be renewed from it
            try:
                renew_portal(st, okta_header)
            finally:
                save_state(st)
        return 0
    if what == "full":  # same 30-second window as the last full sign-in: wait for a new code
        wait = TOTP_STEP + 1 - (time.time() - st.get("full_at", 0))
        if wait > 0:
            time.sleep(wait)
    try:
        creds = read_creds() if what == "full" else None
        if what == "full":
            st["full_at"] = time.time()
        res = sign_in(creds, None if what == "full" else okta_header)
        lines = install(res, what == "full")
    except Exception as exc:
        code = str(getattr(exc, "code", None) or type(exc).__name__)
        st.update(failed_at=time.time(), creds_mtime=creds_mtime, last_error=code)
        if code not in STOP_CODES:
            st.pop("stopped", None)  # an old stop must not outlive the credentials that caused it
        if code in STOP_CODES:
            st["stopped"] = code
            zh, en = STOP_REASON[code]
            notify(t("🔐 <b>服务器自动登录 Monash 失败，已暂停</b>\n"
                     f"原因：<code>{code}</code>（{zh}）。为免账号被锁不会自动重试。\n"
                     "修好后在服务器运行 <code>scripts/okta-auth-setup.sh</code>",
                     "🔐 <b>The server's Monash sign-in failed and is paused</b>\n"
                     f"Reason: <code>{code}</code> ({en}). It won't retry, so the account isn't locked.\n"
                     "Fix it, then run <code>scripts/okta-auth-setup.sh</code> on the server"))
        elif st.get("notified_error") != code:
            st["notified_error"] = code
            notify(t(f"⚠️ 服务器自动登录 Monash 没成功：<code>{code}</code>，一小时后再试",
                     f"⚠️ The server could not sign in to Monash: <code>{code}</code>. Trying again in an hour"))
        save_state(st)
        log("failed", f"{what}: {code}: {str(getattr(exc, 'message', '') or '')[:120]}")
        return 1
    first = not st.get("ok_at")
    st = {"ok_at": time.time(), "creds_mtime": creds_mtime, "last": what,
          **{k: st[k] for k in ("full_at", "portal_failed_at", "portal_error", "portal_checked_at") if k in st}}
    save_state(st)  # record the success before anything else can fail
    log("installed", f"{what}: " + "; ".join(lines))
    if what == "full":  # the new Okta session can renew the portal too
        okta_header = ontrack.OKTA_COOKIE.read_text().strip() if ontrack.OKTA_COOKIE.exists() else None
    try:
        line = renew_portal(st, okta_header)
    except Exception as exc:
        line = None
        log("failed", f"portal: {type(exc).__name__}")
    if line:
        lines.append(line)
    save_state(st)
    if first or any("✗" in x for x in lines):
        notify((t("✅ <b>服务器已能自己登录 Monash</b>，以后不用再手动续期\n",
                  "✅ <b>The server can now sign in to Monash by itself</b>; no more manual renewals\n") if first else
                t("⚠️ <b>服务器自动登录有一部分没成功</b>\n", "⚠️ <b>Part of the server's sign-in did not work</b>\n"))
               + "\n".join(lines))
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--force", action="store_true", help="sign in now with password + code")
    ap.add_argument("--status", action="store_true", help="show the plan, change nothing")
    args = ap.parse_args()
    LOCK.parent.mkdir(parents=True, exist_ok=True)
    with open(LOCK, "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return run(force=args.force, dry=args.status)


if __name__ == "__main__":
    sys.exit(main())
