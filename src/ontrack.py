"""Read-only OnTrack (Doubtfire) monitor.

Talks to the OnTrack REST API directly with GET requests only (ontrack-cli 0.3.2
crashes on Monash's empty `target_due_date`). Login is the browser's long-lived
`refresh_token` cookie (saved by ontrack-login.sh in $MONASH_MONITOR_HOME/secrets/ontrack.env);
it is exchanged at /api/auth/access-token for ~15-minute access tokens, cached in
secrets/ontrack.access.json. Nothing is ever sent to any host but OnTrack.

Pushes: task status changes, new tutor comments (count only — fetching comments would
mark them read), and target-date reminders for tasks that still need work. Task rows
are stored under `ontrack:tasks` for the briefing, /due and /ontrack.
"""

from __future__ import annotations

import html
import http.cookiejar
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, time as dtime, timedelta, timezone
from pathlib import Path
from typing import Callable

import paths
from i18n import is_en, t as tr

BASE = "https://ontrack.infotech.monash.edu"
CRED_FILE = paths.SECRETS / "ontrack.env"
# OnTrack signs in through Monash's Okta SSO, so the monitor can mint a fresh
# refresh_token from a stored Okta browser session (okta-login.sh or /okta) instead of
# the student pasting an OnTrack cookie every week.
OKTA_COOKIE = paths.SECRETS / "okta.cookie"
OKTA_HOST = "monashuni.okta.com"
ONTRACK_HOST = "ontrack.infotech.monash.edu"
BROWSER_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/130 Safari/537.36")
_last_renew = 0.0  # at most one Okta renewal attempt per 10 minutes, so a dead Okta can't loop
ALLOWED_PATHS = (re.compile(r"^projects$"), re.compile(r"^projects/\d+$"), re.compile(r"^units/\d+$"))

STATUS = {
    "not_started": "未开始", "working_on_it": "进行中", "need_help": "需要帮助",
    "ready_for_feedback": "待反馈", "redo": "重做", "fix_and_resubmit": "修改后重交",
    "discuss": "待讨论", "rediscuss": "再讨论", "demonstrate": "待演示",
    "attention_required": "需要处理", "complete": "已完成", "fail": "未通过",
    "time_exceeded": "已超时", "feedback_exceeded": "反馈次数用尽",
    "assess_in_portfolio": "在作品集中评估",
}
STATUS_EN = {
    "not_started": "Not started", "working_on_it": "Working on it", "need_help": "Need help",
    "ready_for_feedback": "Ready for feedback", "redo": "Redo", "fix_and_resubmit": "Fix and resubmit",
    "discuss": "Discuss", "rediscuss": "Re-discuss", "demonstrate": "Demonstrate",
    "attention_required": "Attention required", "complete": "Complete", "fail": "Fail",
    "time_exceeded": "Time exceeded", "feedback_exceeded": "Feedback exceeded",
    "assess_in_portfolio": "Assess in portfolio",
}
GRADES = {0: "P", 1: "C", 2: "D", 3: "HD"}
# statuses that need the student to act
TODO = {"not_started", "working_on_it", "need_help", "redo", "fix_and_resubmit", "attention_required"}
GOOD = {"complete", "discuss", "demonstrate", "assess_in_portfolio"}
BAD = {"redo", "fix_and_resubmit", "fail", "time_exceeded", "feedback_exceeded", "attention_required"}


class OnTrackAuthError(RuntimeError):
    pass


ACCESS_FILE = paths.SECRETS / "ontrack.access.json"
EXPIRY_FILE = paths.SECRETS / "ontrack.refresh_expiry"  # cookie's Expires (ISO, UTC)


def refresh_expiry() -> datetime | None:
    try:
        return datetime.fromisoformat(EXPIRY_FILE.read_text().strip().replace("Z", "+00:00"))
    except (OSError, ValueError):
        return None


def credentials() -> dict[str, str] | None:
    """Long-lived login: username + the browser's `refresh_token` cookie."""
    if not CRED_FILE.exists():
        return None
    env = {}
    for line in CRED_FILE.read_text().splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip()
    if env.get("ONTRACK_USERNAME") and env.get("ONTRACK_REFRESH"):
        return env
    return None


def _write_secret(path: Path, text: str) -> None:
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")  # per-process: monitor and autologin may both write
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(text)
    os.replace(tmp, path)


def _exchange(base: str, timeout: int) -> dict:
    """POST /api/auth/access-token with the refresh cookie → short-lived access token.

    If OnTrack rotates the refresh cookie (Set-Cookie), the new value is stored.
    """
    creds = credentials()
    if not creds:
        raise OnTrackAuthError("not signed in")
    req = urllib.request.Request(f"{base}/api/auth/access-token", method="POST",
                                 data=json.dumps({"delete_auth_token": False}).encode(), headers={
        "Cookie": f"username={creds['ONTRACK_USERNAME']}; refresh_token={creds['ONTRACK_REFRESH']}",
        "Content-Type": "application/json", "Accept": "application/json", "User-Agent": "monash-monitor"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode())
            rotated = None
            for header in resp.headers.get_all("Set-Cookie") or []:
                m = re.match(r"\s*refresh_token=([^;]+)", header)
                if m and m.group(1) not in ("", creds["ONTRACK_REFRESH"]):
                    rotated = m.group(1)
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403, 419):
            raise OnTrackAuthError(f"refresh HTTP {exc.code}") from None
        raise RuntimeError(f"OnTrack token exchange: HTTP {exc.code}") from None
    if rotated:
        _write_secret(CRED_FILE, f"ONTRACK_USERNAME={creds['ONTRACK_USERNAME']}\nONTRACK_REFRESH={rotated}\n")
        print("ontrack: refresh_token rotated by OnTrack", file=sys.stderr)
    token = payload.get("auth_token") if isinstance(payload, dict) else None
    if not token:  # OnTrack answers 200 with `null` once the refresh cookie is no longer valid
        try:
            age = (time.time() - CRED_FILE.stat().st_mtime) / 3600
            exp = refresh_expiry()
            print(f"ontrack: refresh_token rejected {age:.1f}h after it was stored"
                  + (f" (cookie said it lasts until {exp:%Y-%m-%d %H:%M} UTC)" if exp else ""), file=sys.stderr)
        except OSError:
            pass
        raise OnTrackAuthError("refresh_token rejected (signed out or expired)")
    try:
        expiry = datetime.fromisoformat(str(payload.get("auth_token_expiry")).replace("Z", "+00:00")).timestamp()
    except ValueError:
        expiry = time.time() + 600
    access = {"token": token, "expiry": expiry, "username": (payload.get("user") or {}).get("username") or creds["ONTRACK_USERNAME"]}
    _write_secret(ACCESS_FILE, json.dumps(access))
    return access


def access_token(base: str = BASE, timeout: int = 30, force: bool = False) -> dict:
    if not force and ACCESS_FILE.exists():
        try:
            cached = json.loads(ACCESS_FILE.read_text())
            if cached.get("expiry", 0) - time.time() > 120:
                return cached
        except (ValueError, OSError):
            pass
    try:
        return _exchange(base, timeout)
    except OnTrackAuthError:
        global _last_renew
        if time.time() - _last_renew < 600 or not OKTA_COOKIE.exists():
            raise
        _last_renew = time.time()
        renew_from_okta(base, timeout)  # raises OnTrackAuthError when Okta can't help either
        return _exchange(base, timeout)


def _hidden_inputs(page: str) -> dict[str, str]:
    out = {}
    for tag in re.findall(r"<input\b[^>]*>", page, re.I):
        name = re.search(r'\bname="([^"]*)"', tag)
        value = re.search(r'\bvalue="([^"]*)"', tag, re.S)
        if name:
            out[html.unescape(name.group(1))] = html.unescape(value.group(1)) if value else ""
    return out


def okta_jar(cookie_header: str) -> http.cookiejar.CookieJar:
    jar = http.cookiejar.CookieJar()
    for part in cookie_header.strip().split(";"):
        if "=" in part:
            k, v = part.strip().split("=", 1)
            jar.set_cookie(http.cookiejar.Cookie(0, k, v, None, False, OKTA_HOST, False, False, "/",
                                                 True, True, None, False, None, None, {}))
    return jar


def okta_session(cookie_header: str, timeout: int = 30, opener=None) -> dict | None:
    """Okta's own view of a pasted browser session (status, expiresAt …); None when it is signed out."""
    opener = opener or urllib.request.build_opener(urllib.request.HTTPCookieProcessor(okta_jar(cookie_header)))
    req = urllib.request.Request(f"https://{OKTA_HOST}/api/v1/sessions/me",
                                 headers={"Accept": "application/json", "User-Agent": BROWSER_UA})
    try:
        with opener.open(req, timeout=timeout) as resp:
            info = json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403, 404):
            return None
        raise
    return info if isinstance(info, dict) and info.get("status") == "ACTIVE" else None


def renew_from_okta(base: str = BASE, timeout: int = 30, opener=None, jar=None) -> bool:
    """Get a fresh OnTrack refresh_token from the stored Okta session (SAML sign-in).

    Same thing the browser does silently: OnTrack → Okta (already signed in) → auto-posted
    SAML answer → OnTrack sets a new refresh_token cookie. No password, no MFA. Raises
    OnTrackAuthError when there is no Okta session on file or Okta wants a real sign-in.
    """
    seen = None
    if jar is None:
        if not OKTA_COOKIE.exists():
            raise OnTrackAuthError("no Okta session on file")
        seen = OKTA_COOKIE.read_text()
        jar = okta_jar(seen)
    opener = opener or urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))

    def fetch(url: str, data: dict | None = None) -> tuple[str, str]:
        req = urllib.request.Request(
            url, data=urllib.parse.urlencode(data).encode() if data is not None else None,
            headers={"User-Agent": BROWSER_UA, "Accept": "text/html,application/json,*/*",
                     **({"Content-Type": "application/x-www-form-urlencoded"} if data is not None else {})})
        try:
            with opener.open(req, timeout=timeout) as resp:
                return resp.geturl(), resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            raise OnTrackAuthError(f"Okta sign-in: HTTP {exc.code} from {urllib.parse.urlparse(url).netloc}") from None

    def token():
        return next((c for c in jar if c.name == "refresh_token" and c.domain.lstrip(".").endswith(ONTRACK_HOST)
                     and c.value), None)

    _, page = fetch(f"{base}/api/auth/method")
    try:
        start = (json.loads(page) or {}).get("redirect_to")
    except ValueError:
        start = None
    if not start or urllib.parse.urlparse(start).netloc != OKTA_HOST:
        raise OnTrackAuthError("OnTrack did not offer the Okta sign-in")
    url, page = fetch(start)
    for _ in range(5):  # follow the auto-submitted forms (Okta → OnTrack)
        if token():
            break
        action = re.search(r'<form\b[^>]*\baction="([^"]+)"', page, re.I)
        fields = _hidden_inputs(page)
        if not action or "SAMLResponse" not in fields:
            break
        target = urllib.parse.urljoin(url, html.unescape(action.group(1)))
        if urllib.parse.urlparse(target).netloc != ONTRACK_HOST or not target.startswith("https://"):
            raise OnTrackAuthError(f"unexpected sign-in target {urllib.parse.urlparse(target).netloc}")
        url, page = fetch(target, fields)
    # OnTrack's SAML callback (/api/auth/jwt) sets no cookie: it redirects the browser to
    # /sign_in?authToken=<one-time>&username=..., and the web app trades that at POST /api/auth.
    handoff = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
    if not token() and handoff.get("authToken") and handoff.get("username"):
        req = urllib.request.Request(f"{base}/api/auth", method="POST", data=json.dumps({
            "username": handoff["username"][0], "auth_token": handoff["authToken"][0], "remember": True}).encode(),
            headers={"Content-Type": "application/json", "Accept": "application/json", "User-Agent": BROWSER_UA})
        try:
            with opener.open(req, timeout=timeout) as resp:
                resp.read()
        except urllib.error.HTTPError as exc:
            raise OnTrackAuthError(f"OnTrack sign-in: HTTP {exc.code}") from None
    fresh = token()
    if not fresh:
        raise OnTrackAuthError("Okta session expired")
    creds = credentials() or {}
    username = next((urllib.parse.unquote(c.value) for c in jar if c.name == "username"
                     and c.domain.lstrip(".").endswith(ONTRACK_HOST) and c.value), None) or creds.get("ONTRACK_USERNAME")
    if not username:
        raise OnTrackAuthError("renewed OnTrack login is missing a username")
    _write_secret(CRED_FILE, f"ONTRACK_USERNAME={username}\nONTRACK_REFRESH={fresh.value}\n")
    try:
        ACCESS_FILE.unlink()
    except OSError:
        pass
    if fresh.expires:
        _write_secret(EXPIRY_FILE, datetime.fromtimestamp(fresh.expires, timezone.utc).isoformat())
    rotated = [f"{c.name}={c.value}" for c in jar if c.domain.lstrip(".").endswith(OKTA_HOST)]
    # keep the shared Okta session alive — unless someone (autologin, a Chrome push, /okta) replaced it meanwhile
    if rotated and (seen is None or (OKTA_COOKIE.exists() and OKTA_COOKIE.read_text() == seen)):
        _write_secret(OKTA_COOKIE, "; ".join(rotated))
    print("ontrack: login renewed via Okta", file=sys.stderr)
    return True


def api_get(path: str, base: str = BASE, timeout: int = 30):
    """GET one allow-listed API path. Never sends anything but GET (plus the token exchange)."""
    if not any(p.match(path) for p in ALLOWED_PATHS):
        raise ValueError(f"OnTrack path not allowed: {path}")
    for attempt in (0, 1):
        access = access_token(base, timeout, force=attempt == 1)
        req = urllib.request.Request(f"{base}/api/{path}", method="GET", headers={
            "Username": access["username"], "Auth-Token": access["token"],
            "Accept": "application/json", "User-Agent": "monash-monitor"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode())
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403, 419) and attempt == 0:
                continue  # access token expired early: exchange again once
            if exc.code in (401, 403, 419):
                raise OnTrackAuthError(f"HTTP {exc.code}") from None
            raise RuntimeError(f"OnTrack {path}: HTTP {exc.code}") from None


def _date(value) -> date | None:
    try:
        return date.fromisoformat(str(value)[:10]) if value else None
    except ValueError:
        return None


def snapshot(get: Callable = api_get) -> list[dict]:
    """All task definitions of every active project, merged with the student's task state."""
    rows = []
    for proj in get("projects") or []:
        unit = proj.get("unit") or {}
        if unit.get("active") is False or (unit.get("my_role") and unit["my_role"] != "Student"):
            continue
        pid = proj["id"]
        detail = get(f"projects/{pid}")
        unit_id = detail.get("unit_id") or unit.get("id")
        defs = (get(f"units/{unit_id}") or {}).get("task_definitions") or []
        mine = {t.get("task_definition_id"): t for t in detail.get("tasks") or []}
        target_grade = detail.get("target_grade", proj.get("target_grade"))
        for d in defs:
            t = mine.get(d.get("id")) or {}
            rows.append({
                "project": pid, "unit": unit.get("code") or str(unit_id), "def": d.get("id"),
                "abbr": d.get("abbreviation") or "", "name": d.get("name") or "",
                "grade": d.get("target_grade") or 0,
                "relevant": target_grade is None or (d.get("target_grade") or 0) <= target_grade,
                "start": d.get("start_date"), "target": d.get("target_date"),
                "due": t.get("due_date") or d.get("due_date"),
                "status": t.get("status") or "not_started",
                "submitted": t.get("submission_date"), "new_comments": t.get("num_new_comments") or 0,
                "url": f"{BASE}/projects/{pid}/dashboard/{d.get('abbreviation') or ''}",
            })
    return rows


def label(status: str) -> str:
    return (STATUS_EN if is_en() else STATUS).get(status, status.replace("_", " "))


def check_ontrack(cfg: dict, state, tz, esc: Callable, get: Callable = api_get) -> list[str]:
    if not credentials() and get is api_get:
        return []
    lines = []
    # The token now renews itself from the stored Okta session (see renew_from_okta), so the
    # only time the student must act is when that Okta session is gone too — warn just for that.
    exp = refresh_expiry() if get is api_get else None
    if exp and not OKTA_COOKIE.exists():
        left = exp - datetime.now(exp.tzinfo)
        if left <= timedelta(hours=cfg.get("relogin_warn_hours", 24)) and state.get("ontrack:relogin", exp.isoformat()) is None:
            state.put("ontrack:relogin", exp.isoformat(), {"at": int(time.time())})
            when = f"{exp.astimezone(tz):%m/%d %H:%M}"
            lines.append(tr(f"🔐 <b>OnTrack 登录将于 {when} 过期</b>\n"
                            "服务器上还没有 Okta 会话来自动续期。在 Telegram 发 /okta，"
                            "或在服务器运行 <code>scripts/okta-login.sh</code>",
                            f"🔐 <b>The OnTrack login expires {when}</b>\n"
                            "There's no Okta session on the server to renew it. Send /okta here, "
                            "or run <code>scripts/okta-login.sh</code> on the server"))
    rows = snapshot(get)
    now = datetime.now(tz)
    baseline = not state.baselined("ontrack:tasks")
    for r in rows:
        key = f"{r['project']}:{r['def']}"
        prev = state.get("ontrack:tasks", key)
        old = prev[1] if prev else None
        tag = f"<b>[OnTrack {esc(r['unit'])}]</b> <a href=\"{esc(r['url'])}\">{esc(r['abbr'])} {esc(r['name'])}</a>"
        if old and not baseline:
            if old.get("status") != r["status"]:
                icon = "🎉" if r["status"] in GOOD else "⚠️" if r["status"] in BAD else "📝"
                lines.append(f"{icon} {tag}\n" + tr("状态：", "Status: ")
                             + f"{esc(label(old.get('status')))} → <b>{esc(label(r['status']))}</b>")
            if r["new_comments"] > (old.get("new_comments") or 0):
                n = r["new_comments"]
                lines.append(f"💬 {tag}\n" + tr(f"导师有 <b>{n}</b> 条新评论（去 OnTrack 查看）",
                                                f"<b>{n}</b> new tutor comment{'s' if n != 1 else ''} (open OnTrack to read)"))
        # target-date reminders for work still to do
        target = _date(r["target"])
        if target and r["relevant"] and r["status"] in TODO and not baseline:
            end = datetime.combine(target, dtime(23, 59), tz)
            left = end - now
            for hours in sorted(cfg.get("reminder_hours", [72, 24])):  # tightest threshold first
                if timedelta(0) < left <= timedelta(hours=hours):
                    rkey = f"{key}:{target}:{hours}"
                    if state.get("ontrack:reminders", rkey) is None:
                        for h in cfg.get("reminder_hours", [72, 24]):  # this reminder covers the wider ones too
                            if h >= hours:
                                state.put("ontrack:reminders", f"{key}:{target}:{h}", {"at": int(time.time())})
                        due = _date(r["due"])
                        hrs, grade, status = int(left.total_seconds() // 3600), GRADES.get(r["grade"], ""), esc(label(r["status"]))
                        lines.append(tr(f"⏰ {tag}（{grade}）\n目标日 <b>{target:%m/%d}</b>（剩 {hrs} 小时）"
                                        + (f"，最终截止 {due:%m/%d}" if due else "") + f"，当前：{status}",
                                        f"⏰ {tag} ({grade})\nTarget date <b>{target:%m/%d}</b> ({hrs} h left)"
                                        + (f", final due {due:%m/%d}" if due else "") + f", now: {status}"))
                    break
        state.put("ontrack:tasks", key, r)
    state.mark_baselined("ontrack:tasks")
    return lines


def stored_rows(state) -> list[dict]:
    return [json.loads(d) for (d,) in state.db.execute("SELECT data FROM items WHERE source='ontrack:tasks'")]


def summary(state, esc: Callable, today: date) -> str:
    """OnTrack tasks grouped: ⏳ 未完成 / 📤 已提交待反馈 / ✅ 已完成."""
    rows = [r for r in stored_rows(state) if r.get("relevant")]
    if not rows:
        return tr("📝 还没有 OnTrack 数据（未登录或尚未检查）", "📝 No OnTrack data yet (not signed in, or not checked yet)")
    out = []
    for unit in sorted({r["unit"] for r in rows}):
        mine = sorted((r for r in rows if r["unit"] == unit), key=lambda r: (r.get("target") or "9", r["abbr"]))
        done = [r for r in mine if r["status"] in GOOD]
        waiting = [r for r in mine if r["status"] not in GOOD and r["status"] not in TODO and r["status"] not in BAD]
        todo = [r for r in mine if r["status"] in TODO or r["status"] in BAD]
        out.append(f"📝 <b>OnTrack {esc(unit)}</b>  ✅ {len(done)} · 📤 {len(waiting)} · ⏳ {len(todo)}"
                   + tr(f"（共 {len(mine)}）", f" ({len(mine)} in all)"))

        def line(r, icon):
            target, due = _date(r.get("target")), _date(r.get("due"))
            when = tr(f" · 目标 {target:%m/%d}", f" · target {target:%m/%d}") if target else ""
            if icon == "⏳" and target:
                days = (target - today).days
                when += (tr("（已过目标日）", " (past target)") if days < 0 else tr("（今天）", " (today)") if days == 0
                         else tr(f"（还有 {days} 天）", f" (in {days} day{'s' if days != 1 else ''})"))
                if due:
                    when += tr(f" · 截止 {due:%m/%d}", f" · due {due:%m/%d}")
            extra = f" · 💬{r['new_comments']}" if r.get("new_comments") else ""
            grade = GRADES.get(r["grade"], "")
            return (f"{icon} {esc(r['abbr'])} {esc(r['name'])}" + tr(f"（{grade}）", f" ({grade})")
                    + f"{' · ' + esc(label(r['status'])) if icon != '✅' else ''}{when if icon != '✅' else ''}{extra}")

        upcoming = [r for r in todo if r["status"] in BAD or not _date(r.get("target"))
                    or _date(r.get("target")) <= today + timedelta(days=14)]
        later = len(todo) - len(upcoming)
        out.append(tr(f"⏳ <b>未完成（{len(todo)}）</b>", f"⏳ <b>To do ({len(todo)})</b>") if todo
                   else tr("⏳ <b>未完成</b>：没有 ✨", "⏳ <b>To do</b>: nothing ✨"))
        out += [line(r, "⚠️" if r["status"] in BAD else "⏳") for r in upcoming]
        if later:
            out.append(tr(f"… 另有 {later} 项目标日在两周以后", f"… and {later} more with targets over two weeks away"))
        if waiting:
            out.append(tr(f"📤 <b>已提交，等待反馈（{len(waiting)}）</b>", f"📤 <b>Submitted, awaiting feedback ({len(waiting)})</b>"))
            out += [line(r, "📤") for r in waiting]
        if done:  # the long finished list folds away (tap to open)
            out.append("<blockquote expandable>" + tr(f"✅ <b>已完成 {len(done)} 项</b>（点开查看）\n",
                                                      f"✅ <b>{len(done)} done</b> (tap to open)\n")
                       + "\n".join(line(r, "✅") for r in done) + "</blockquote>")
        out.append("")
    return "\n".join(out).strip()
