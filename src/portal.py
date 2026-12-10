"""Monash student portal (home.student.monash): exam timetable only.

Login is the portal's own Firebase session: secrets/portal.json holds
{"apiKey", "refreshToken", "uid"} copied once from the signed-in portal tab
(portal-login.sh), or signed in again from a live Okta session (renew_from_okta, used by the
optional okta_autologin.py). Each check exchanges the refresh token at Google's
securetoken endpoint for a short-lived ID token (rotation is saved), then reads
GET /api/student/userEvents and keeps only events with eventType == "exam".
Nothing is written to the portal, and no grades, identity or class data is kept.
"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import paths
from i18n import t, weekday

ORIGIN = "https://home.student.monash"
EVENTS_URL = f"{ORIGIN}/api/student/userEvents?strict=false"
TOKEN_URL = "https://securetoken.googleapis.com/v1/token"
# Sign-in from a live Okta session, the way the portal page itself does it: its backend runs the Okta
# authorization-code flow and hands back a Firebase custom token, exchanged at Google for the login.
SSO_LOGIN_URL = f"{ORIGIN}/sso/authorization_code/login"
CUSTOM_TOKEN_URL = f"{ORIGIN}/sso/authorization_code/firebase_custom_token"
CUSTOM_SIGNIN_URL = "https://identitytoolkit.googleapis.com/v1/accounts:signInWithCustomToken"
WEB_API_KEY = "AIzaSyAobRCA_WrVwH2oYf5FGhfS9OH75CeSaM4"  # the portal's public Firebase web key (served in its page; not a secret)
SECRETS = paths.SECRETS
CRED_FILE = SECRETS / "portal.json"
UA = "Mozilla/5.0 (X11; Linux x86_64) monash-monitor"
TZ_NAMES = {"kuala lumpur": "Asia/Kuala_Lumpur", "malaysia": "Asia/Kuala_Lumpur", "melbourne": "Australia/Melbourne",
            "sydney": "Australia/Sydney", "prato": "Europe/Rome", "suzhou": "Asia/Shanghai"}
SEAT_RE = re.compile(r"seat\s*(?:number|no\.?)?\s*:\s*([A-Za-z0-9-]+)", re.I)


class PortalAuthError(RuntimeError):
    pass


class ExamsUnavailable(RuntimeError):
    """The portal answered but has no usable exam timetable (not published yet)."""


def credentials() -> dict | None:
    if not CRED_FILE.exists():
        return None
    try:
        data = json.loads(CRED_FILE.read_text())
    except (OSError, ValueError):  # unreadable or half-written: treat as signed out, never crash
        return None
    return data if isinstance(data, dict) and all(data.get(k) for k in ("apiKey", "refreshToken", "uid")) else None


def _save(data: dict) -> None:
    tmp = CRED_FILE.with_name(f"{CRED_FILE.name}.{os.getpid()}.tmp")  # per-process: monitor and autologin may both save
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump({k: data[k] for k in ("apiKey", "refreshToken", "uid")}, fh)
    os.replace(tmp, CRED_FILE)


def _http(req: urllib.request.Request, timeout: int = 30, opener=None) -> tuple[int, dict, dict]:
    try:
        with (opener.open if opener else urllib.request.urlopen)(req, timeout=timeout) as resp:
            body = resp.read().decode() or "null"
            return resp.status, dict(resp.headers.items()), json.loads(body)
    except urllib.error.HTTPError as exc:
        try:
            payload = json.loads(exc.read().decode() or "null")
        except Exception:
            payload = None
        return exc.code, {}, payload


def id_token(cred: dict) -> str:
    """Exchange the stored refresh token; save the rotated one before using the ID token."""
    req = urllib.request.Request(
        f"{TOKEN_URL}?key={urllib.parse.quote(cred['apiKey'])}", method="POST",
        data=urllib.parse.urlencode({"grant_type": "refresh_token", "refresh_token": cred["refreshToken"]}).encode(),
        headers={"Content-Type": "application/x-www-form-urlencoded", "Origin": ORIGIN, "Referer": ORIGIN + "/",
                 "User-Agent": UA})
    status, _, token = _http(req)
    if status in (400, 401, 403):
        raise PortalAuthError("portal refresh token rejected")
    if status != 200 or not isinstance(token, dict) or not token.get("id_token"):
        raise RuntimeError(f"portal token exchange failed: HTTP {status}")
    if token.get("user_id") != cred["uid"]:
        raise PortalAuthError("portal token belongs to another account")
    if token.get("refresh_token") and token["refresh_token"] != cred["refreshToken"]:
        _save({**cred, "refreshToken": token["refresh_token"]})
    return token["id_token"]


def fetch_events(cred: dict | None = None) -> dict:
    cred = cred or credentials()
    if not cred:
        raise PortalAuthError("no portal login saved")
    req = urllib.request.Request(EVENTS_URL, headers={
        "Authorization": f"Bearer {id_token(cred)}", "Accept": "application/json",
        "Origin": ORIGIN, "Referer": ORIGIN + "/", "User-Agent": UA})
    status, _, body = _http(req, timeout=45)
    if status in (401, 403):
        raise PortalAuthError(f"portal rejected the session (HTTP {status})")
    if status != 200 or not isinstance(body, dict):
        raise RuntimeError(f"portal events failed: HTTP {status}")
    return body



def _jwt_claims(token) -> dict:
    """Claims of a JWT (not verified: only to read our own uid from Google's reply)."""
    import base64
    try:
        part = str(token).split(".")[1]
        return json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
    except Exception:
        return {}


def renew_from_okta(okta_header: str, timeout: int = 30, opener=None) -> dict:
    """Sign in to the portal with a live Okta session (no password, no MFA) and save the new login.

    Returns the saved {apiKey, refreshToken, uid}. PortalAuthError when Okta or the portal says no."""
    import ontrack
    opener = opener or urllib.request.build_opener(urllib.request.HTTPCookieProcessor(ontrack.okta_jar(okta_header)))
    ua = {"User-Agent": ontrack.BROWSER_UA}
    start = f"{SSO_LOGIN_URL}?redirect_uri={urllib.parse.quote(ORIGIN + '/', safe='')}"
    try:
        with opener.open(urllib.request.Request(start, headers=ua), timeout=timeout) as resp:
            landed = resp.geturl()
    except urllib.error.HTTPError as exc:
        landed = exc.geturl() if urllib.parse.urlsplit(exc.geturl()).path.endswith("/callback") else None
        if not landed:
            raise RuntimeError(f"portal sign-in start failed: HTTP {exc.code}") from None
    url = urllib.parse.urlsplit(landed)
    q = urllib.parse.parse_qs(url.query)
    if url.netloc != urllib.parse.urlsplit(ORIGIN).netloc or not url.path.endswith("/callback"):
        raise PortalAuthError("Okta session not accepted (sent to the sign-in page)")
    if q.get("error") or not q.get("code") or not q.get("state"):
        raise PortalAuthError(f"Okta refused the portal: {(q.get('error') or ['no code'])[0]}")
    hdr = {**ua, "Accept": "application/json", "Origin": ORIGIN, "Referer": landed}
    status, _, body = _http(urllib.request.Request(
        f"{CUSTOM_TOKEN_URL}?" + urllib.parse.urlencode({"code": q["code"][0], "state": q["state"][0],
                                                         "isAccessingViaDemo": "false"}), headers=hdr),
        timeout=timeout, opener=opener)
    if status == 403:
        raise PortalAuthError("portal refused this account (HTTP 403)")
    custom = body.get("firebase_custom_token") if isinstance(body, dict) else None
    if status != 200 or not custom:
        raise RuntimeError(f"portal custom token failed: HTTP {status}")
    old = credentials() or {}
    key = old.get("apiKey") or WEB_API_KEY
    status, _, tok = _http(urllib.request.Request(
        f"{CUSTOM_SIGNIN_URL}?key={urllib.parse.quote(key)}", method="POST",
        data=json.dumps({"token": custom, "returnSecureToken": True}).encode(),
        headers={**ua, "Content-Type": "application/json", "Origin": ORIGIN, "Referer": ORIGIN + "/"}),
        timeout=timeout)
    uid = (tok.get("localId") or _jwt_claims(tok.get("idToken")).get("user_id")) if isinstance(tok, dict) else None
    if status != 200 or not isinstance(tok, dict) or not tok.get("refreshToken") or not uid:
        raise RuntimeError(f"portal Firebase sign-in failed: HTTP {status}")
    if old.get("uid") and old["uid"] != uid:
        raise PortalAuthError("Okta session belongs to another portal account")
    cred = {"apiKey": key, "refreshToken": tok["refreshToken"], "uid": uid}
    _save(cred)
    return cred

def _tz(data: dict) -> ZoneInfo:
    loc = str(data.get("timezoneLocation") or "").strip()
    try:
        return ZoneInfo(loc)
    except Exception:
        pass
    name = TZ_NAMES.get(loc.lower()) or ("Asia/Kuala_Lumpur" if data.get("campus") == "MA" or not loc else None)
    return ZoneInfo(name or "Asia/Kuala_Lumpur")


def parse_exams(body: dict) -> list[dict]:
    """Exam events → [{id, unit, title, kind, start, end, location, seat, notes}] (ISO times, local zone)."""
    flags = body.get("errorFlags") or {}
    if flags.get("exams") not in (0, None) or not isinstance(body.get("events"), list):
        raise ExamsUnavailable("exam timetable not available")
    out, seen = [], set()
    for e in body["events"]:
        if not isinstance(e, dict) or e.get("eventType") != "exam":
            continue
        data = e.get("data") or {}
        try:
            start_ms, end_ms = int(float(e["start"]["time"])), int(float(e["end"]["time"]))
        except Exception:
            continue
        unit = str(data.get("unitCode") or "").strip()
        if not unit or end_ms <= start_ms:
            continue
        kind = str(data.get("activityType") or "Exam")
        eid = str(e.get("uuid") or f"{unit}:{start_ms}:{kind}")
        if eid in seen:
            continue
        seen.add(eid)
        tz = _tz(data)
        loc_data = (e.get("location") or {}).get("data")
        if isinstance(loc_data, dict):
            location = str(loc_data.get("description") or "")
        elif isinstance(loc_data, list):
            location = ", ".join(f"{r.get('buildingName') or ''} {r.get('roomName') or ''}".strip()
                                 for r in loc_data if isinstance(r, dict) and r.get("roomName"))
        else:
            location = ""
        seat = SEAT_RE.search(location)
        out.append({
            "id": eid, "unit": unit, "title": str(data.get("unitTitle") or unit), "kind": kind,
            "start": datetime.fromtimestamp(start_ms / 1000, timezone.utc).astimezone(tz).isoformat(),
            "end": datetime.fromtimestamp(end_ms / 1000, timezone.utc).astimezone(tz).isoformat(),
            "location": location.strip(), "seat": seat.group(1) if seat else None,
            "notes": str(data.get("notes") or "").strip()[:300] or None,
        })
    return sorted(out, key=lambda x: x["start"])


# ------------------------------------------------------------------ monitor check

WATCH = ("start", "end", "location", "seat", "kind")
LABEL = {"start": ("开始时间", "start time"), "end": ("结束时间", "end time"), "location": ("地点", "venue"),
         "seat": ("座位", "seat"), "kind": ("类型", "type")}


def fmt_exam(x: dict, esc, with_countdown: datetime | None = None) -> str:
    s, e = datetime.fromisoformat(x["start"]), datetime.fromisoformat(x["end"])
    line = (f"<b>{esc(x['unit'])}</b> {esc(x['kind'])}\n"
            f"   🗓 {s:%m/%d} {weekday(s.weekday())} {s:%H:%M}–{e:%H:%M}")
    if with_countdown:
        left = s - with_countdown
        sd = s.astimezone(with_countdown.tzinfo).date() if s.tzinfo and with_countdown.tzinfo else s.date()
        days_left = (sd - with_countdown.date()).days  # calendar days: tomorrow 9am seen at 8pm today is "1 day"
        if days_left >= 1:
            when = t(f"还有 {days_left} 天", f"in {days_left} days" if days_left > 1 else "in 1 day")
        else:
            when = t("今天", "today") if left.total_seconds() > 0 else t("已结束", "finished")
        line += t(f"（{when}）", f" ({when})")
    if x.get("location"):
        line += f"\n   📍 {esc(x['location'])}"
    if x.get("seat") and x["seat"] not in (x.get("location") or ""):
        line += f"  💺 {esc(x['seat'])}"
    return line


def check_exams(cfg: dict, state, tz: ZoneInfo, esc, fetch=fetch_events) -> list[str]:
    """Push new / changed exams and reminders; silent when nothing is published yet."""
    if credentials() is None and fetch is fetch_events:
        return []  # not set up: stay quiet (the briefing shows how to enable it)
    last = state.flag("portal:checked")
    if last and time.time() - last[1] < cfg.get("minutes", 60) * 60 - 30:
        return []  # the timetable changes rarely: once an hour is plenty
    try:
        exams = parse_exams(fetch())
    except ExamsUnavailable:
        state.set_flag("portal:checked")
        return []
    state.set_flag("portal:checked")
    lines: list[str] = []
    baseline = not state.baselined("portal:exams")
    current = {x["id"]: x for x in exams}
    for eid, x in current.items():
        old = state.get("portal:exams", eid)
        if not baseline:
            if old is None:
                lines.append(t("🎓 <b>[考试] 新的考试安排</b>\n", "🎓 <b>[Exam] New exam</b>\n") + fmt_exam(x, esc))
            else:
                changed = [k for k in WATCH if old[1].get(k) != x.get(k)]
                if changed:
                    what = t("、", ", ").join(t(*LABEL[k]) for k in changed)
                    lines.append(t(f"🚨 <b>[考试] {esc(x['unit'])} 的{what}有变化</b>\n",
                                   f"🚨 <b>[Exam] {esc(x['unit'])}: {what} changed</b>\n") + fmt_exam(x, esc))
        state.put("portal:exams", eid, x)
    for key, old in list(_rows(state)):
        if key not in current and not baseline and datetime.fromisoformat(old["start"]) > datetime.now(tz):
            was = f"{datetime.fromisoformat(old['start']):%m/%d %H:%M}"
            lines.append(t(f"🚨 <b>[考试] {esc(old['unit'])} {esc(old['kind'])} 已从考试表移除</b>（原定 {was}），请到学生门户确认",
                           f"🚨 <b>[Exam] {esc(old['unit'])} {esc(old['kind'])} was removed from the timetable</b> "
                           f"(was {was}). Please check the student portal."))
            state.db.execute("DELETE FROM items WHERE source='portal:exams' AND key=?", (key,))
    state.mark_baselined("portal:exams")
    now = datetime.now(tz)
    for x in exams:
        start = datetime.fromisoformat(x["start"])
        left_h = (start - now).total_seconds() / 3600
        for hours in sorted(cfg.get("exam_reminder_hours", [168, 24])):
            if 0 < left_h <= hours:
                flag = f"exam:remind:{x['id']}:{x['start']}:{hours}"
                if state.flag(flag) is None:
                    for h in cfg.get("exam_reminder_hours", [168, 24]):
                        if h >= hours:
                            state.set_flag(f"exam:remind:{x['id']}:{x['start']}:{h}")
                    when = (t("明天", "tomorrow") if left_h <= 36
                            else t(f"{int(left_h // 24)} 天后", f"in {int(left_h // 24)} days"))
                    lines.append(t(f"⏰ <b>[考试] {when}考试</b>\n", f"⏰ <b>[Exam] {when}</b>\n") + fmt_exam(x, esc)
                                 + (f"\n   📝 {esc(x['notes'])}" if x.get("notes") else ""))
                break
    return lines


def _rows(state) -> list[tuple[str, dict]]:
    return [(r[0], json.loads(r[1])) for r in
            state.db.execute("SELECT key, data FROM items WHERE source='portal:exams'").fetchall()]


def upcoming(state, tz: ZoneInfo) -> list[dict]:
    now = datetime.now(tz)
    return sorted((x for _, x in _rows(state) if datetime.fromisoformat(x["end"]) > now), key=lambda x: x["start"])


def summary(state, tz: ZoneInfo, esc) -> str:
    if credentials() is None:
        return t("🎓 还没连上学生门户，看不到考试表。\n"
                 "在服务器运行 <code>scripts/portal-login.sh</code> 连接（步骤见脚本开头的说明）",
                 "🎓 The student portal isn't connected, so there's no exam timetable yet.\n"
                 "Run <code>scripts/portal-login.sh</code> on the server (steps are at the top of the script).")
    exams = upcoming(state, tz)
    if not exams:
        checked = state.flag("portal:checked")
        return t("🎓 考试表还没发布（或已全部考完）", "🎓 No exam timetable yet (or all exams are done)") + (
            t("\n<i>最近检查：", "\n<i>Last checked: ") + f"{datetime.fromtimestamp(checked[1], tz):%m/%d %H:%M}</i>"
            if checked else "")
    now = datetime.now(tz)
    return t("🎓 <b>考试安排</b>\n", "🎓 <b>Exams</b>\n") + "\n".join(fmt_exam(x, esc, now) for x in exams)
