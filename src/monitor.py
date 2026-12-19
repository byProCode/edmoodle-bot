#!/usr/bin/env python3
"""Monash Ed + Moodle -> Telegram monitor (read-only).

Every run (systemd timer, default every 10 minutes):
  * Ed:     new threads / announcements and new lessons in every active unit
  * Moodle: new deadlines, deadline reminders (72h / 24h / 3h), new
            announcements, newly released grades
  * Sends one Telegram message per run that has something new.

The first run only records a baseline (plus one "monitor online" message).
Only read commands of `edstem` / `moodle` are executed; known mutation verbs
and `--yes` are rejected before anything runs.

Secrets come from environment variables only:
  TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID
Ed / Moodle credentials stay in the CLIs' own config/caches.
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterable
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))
import classify  # noqa: E402  (local module)
import extensions  # noqa: E402
import media  # noqa: E402
import paths  # noqa: E402
import i18n  # noqa: E402
from i18n import t as tr  # noqa: E402

MUTATION_WORDS = {
    "--yes", "send", "submit", "set", "mark-read", "mark-unread", "reply", "post",
    "delete", "remove", "upload", "star", "unstar", "watch", "unwatch", "upvote",
    "unvote", "logout", "subscribe", "unsubscribe", "finish", "answer", "start",
    "dl", "export", "update", "uninstall",
}
ALLOWED_PROGRAMS = {"moodle", "edstem"}

ED_WEB = "https://edstem.org/{region}/courses/{course}/discussion/{thread}"
ED_LESSON_WEB = "https://edstem.org/{region}/courses/{course}/lessons/{lesson}"

DEFAULT_CONFIG: dict[str, Any] = {
    "language": "zh-CN",  # or "en": language of every Telegram message
    "timezone": "Asia/Kuala_Lumpur",
    "error_alert_hours": 6,
    "outage_minutes": 30,  # a site that is briefly slow or down is only reported once it stays that way
    "preview_chars": 700,
    "ed": {"enabled": True, "region": "au", "units": "auto", "threads_limit": 30, "lessons": True, "images": True},
    "health": {"enabled": True, "domains": [], "cert_days": 14, "disk_pct": 85, "mem_mb": 200,
               "swap_pct": 70, "repeat_hours": 12},
    "ontrack": {"enabled": True, "reminder_hours": [72, 24], "relogin_warn_hours": 24},
    "codes": {"enabled": True, "ocr": True, "classes": []},  # attendance-code reminders (push only, never submit)
    "exams": {"enabled": True, "minutes": 60, "exam_reminder_hours": [168, 24]},
    "calendar": {"enabled": False, "dir": "/var/www/monash-cal"},
    "moodle": {
        "enabled": True,
        "base_url": "https://learning.monash.edu",
        "due_days": 30,
        "reminder_hours": [72, 24, 3],
        "news": True,
        "grades": True,
        "grade_weights": {},
        "materials": True,
        "materials_minutes": 30,
        "files": True,  # send new lecture files / specs as Telegram documents (archived by unit and week)
        "submission_hours": 72,  # read the real submission status for tasks due within this window
        "images": True,
        "keepalive": True,
    },
}


class AuthFailure(RuntimeError):
    pass


class TemporaryFailure(RuntimeError):
    """The site was slow, unreachable or answered 5xx: worth trying again."""


# --------------------------------------------------------------------------- utils

def canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def digest(value: Any) -> str:
    return hashlib.sha256(canonical(value).encode("utf-8")).hexdigest()[:16]


def esc(value: Any) -> str:
    return html.escape(str(value if value is not None else ""), quote=False)


def load_config(config_path: Path) -> dict:
    """config.json merged over DEFAULT_CONFIG; also sets the message language."""
    user_cfg = json.loads(config_path.read_text(encoding="utf-8")) if config_path.exists() else {}
    cfg = deep_merge({**DEFAULT_CONFIG, **extensions.defaults(DEFAULT_CONFIG)}, user_cfg)
    i18n.set_language(cfg.get("language"))
    return cfg


def deep_merge(base: dict, override: dict) -> dict:
    out = {k: deep_merge(v, {}) if isinstance(v, dict) else v for k, v in base.items()}  # never share DEFAULT_CONFIG's dicts
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def first(item: dict, *keys: str, default: Any = None) -> Any:
    for key in keys:
        value = item.get(key)
        if value not in (None, "", [], {}):
            return value
    return default


def as_list(payload: Any) -> list[dict]:
    """Return the main list of records from a CLI JSON payload."""
    if isinstance(payload, list):
        return [x for x in payload if isinstance(x, dict)]
    if isinstance(payload, dict):
        for key in ("items", "results", "data", "threads", "lessons", "due", "news",
                    "discussions", "announcements", "units", "rows"):
            if isinstance(payload.get(key), list):
                return [x for x in payload[key] if isinstance(x, dict)]
        for value in payload.values():
            if isinstance(value, list) and value and isinstance(value[0], dict):
                return value
    return []


# moodle-cli returns at most 20 rows (5 announcements) unless told otherwise. A cut-off deadline list
# looks like finished work: whatever is missing from it counts as done. Always ask for more.
ROWS = ["--limit", "200"]
NEWS_CMD = ["moodle", "news", "--limit", "10", "--json"]  # each row costs a page read on Moodle
NEWS_MAX_AGE = 7 * 86400  # an older announcement seen for the first time is history, not news


def due_list(days: int) -> tuple[list[dict], bool]:
    """(open Moodle tasks, whether that is all of them)."""
    payload = run_json(["moodle", "due", "--days", str(days), *ROWS, "--json"])
    items = as_list(payload)
    total = payload.get("total") if isinstance(payload, dict) else None
    return items, not isinstance(total, int) or total <= len(items)


FORBIDDEN_RE = re.compile(r'"code":\s*"not_found"|do not currently have permissions', re.I)


def grade_reports() -> Any:
    """Grades of every unit. Moodle refusing one unit's report (a hub or support site that closed its
    gradebook) makes the all-units call fail as a whole, so then read unit by unit and skip that one."""
    cmd = ["moodle", "grades", "list", *ROWS, "--json"]
    try:
        return run_json(cmd, timeout_seconds=180)
    except (AuthFailure, TemporaryFailure):
        raise
    except RuntimeError as exc:
        if not FORBIDDEN_RE.search(str(exc)):
            raise
    reports, skipped = [], []
    for unit in as_list(run_json(["moodle", "units", "--json"])):
        uid = first(unit, "id", "unit_id")
        if not uid:
            continue
        try:
            reports.append(run_json(["moodle", "grades", "list", str(uid), *ROWS, "--json"], timeout_seconds=180))
        except (AuthFailure, TemporaryFailure):
            raise
        except RuntimeError as exc:
            if not FORBIDDEN_RE.search(str(exc)):
                raise
            skipped.append(str(first(unit, "code", "name", default=uid)))
    print(f"WARN moodle grades: no access to {', '.join(skipped) or 'one unit'}; read the others one by one",
          file=sys.stderr)
    return reports


def clean_text(text: Any) -> str:
    text = str(text or "").replace("\r", "")
    text = re.sub(r"\[image\]\s*\S+", "", text)  # images are sent with the post itself
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def preview(text: Any, limit: int, meta: str = "") -> str:
    """Body excerpt as a collapsible Telegram blockquote."""
    body = clean_text(text)
    if not body and not meta:
        return ""
    if len(body) > limit:
        body = body[:limit].rstrip() + " …"
    inner = (f"<i>{esc(meta)}</i>\n" if meta else "") + esc(body)
    return f"\n<blockquote expandable>{inner.strip()}</blockquote>"


# ------------------------------------------------------------------------ commands

def validate_command(command: list[str]) -> None:
    if not command or command[0] not in ALLOWED_PROGRAMS:
        raise ValueError("Only moodle and edstem commands are allowed")
    blocked = sorted({p.lower() for p in command[1:]} & MUTATION_WORDS)
    if blocked:
        raise ValueError(f"Mutation command rejected: {', '.join(blocked)}")
    if "--json" not in command:
        raise ValueError("Every command must include --json")


TEMPORARY_RE = re.compile(r'"code":\s*"network"|HTTP (?:5\d\d|429)\b')
RETRY_WAIT = 5
MAX_RETRIES = 4  # per ten minutes: a run of slow answers must not push a check past its 10-minute limit
_retries: list[float] = []


def is_temporary(exc: BaseException) -> bool:
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code >= 500 or exc.code == 429
    if isinstance(exc, (TemporaryFailure, TimeoutError, ConnectionError, urllib.error.URLError,
                        subprocess.TimeoutExpired)):
        return True
    return isinstance(exc, RuntimeError) and not isinstance(exc, AuthFailure) and bool(TEMPORARY_RE.search(str(exc)))


def run_json(command: list[str], timeout_seconds: int = 120) -> Any:
    """Run a read-only CLI command; a network hiccup gets one more try."""
    try:
        return _run_json(command, timeout_seconds)
    except TemporaryFailure:
        now = time.time()
        _retries[:] = [t for t in _retries if t > now - 600]
        if len(_retries) >= MAX_RETRIES:
            raise
        _retries.append(now)
        print(f"RETRY {' '.join(command[:3])}", file=sys.stderr)
        time.sleep(RETRY_WAIT)
        return _run_json(command, timeout_seconds)


def _run_json(command: list[str], timeout_seconds: int) -> Any:
    validate_command(command)
    completed = subprocess.run(
        command, check=False, capture_output=True, text=True,
        timeout=timeout_seconds, stdin=subprocess.DEVNULL, env=os.environ.copy(),
    )
    if completed.returncode == 3:
        raise AuthFailure(f"{command[0]}: authentication failed")
    if completed.returncode != 0:
        message = (completed.stderr.strip() or completed.stdout.strip() or "unknown error")
        kind = TemporaryFailure if TEMPORARY_RE.search(message) else RuntimeError
        raise kind(f"{' '.join(command[:3])}: exit {completed.returncode}: {message[:300]}")
    try:
        return json.loads(completed.stdout or "null")
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"{' '.join(command[:3])}: invalid JSON") from exc


# --------------------------------------------------------------------------- state

class State:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, timeout=60)  # wait instead of failing when runs overlap
        self.db.executescript(
            """
            CREATE TABLE IF NOT EXISTS items (
                source TEXT NOT NULL, key TEXT NOT NULL, hash TEXT NOT NULL,
                data TEXT NOT NULL, first_seen INTEGER NOT NULL,
                PRIMARY KEY (source, key));
            CREATE TABLE IF NOT EXISTS sources (source TEXT PRIMARY KEY, baselined_at INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS flags (name TEXT PRIMARY KEY, value TEXT NOT NULL, at INTEGER NOT NULL);
            """
        )

    def baselined(self, source: str) -> bool:
        return self.db.execute("SELECT 1 FROM sources WHERE source=?", (source,)).fetchone() is not None

    def mark_baselined(self, source: str) -> None:
        self.db.execute("INSERT OR IGNORE INTO sources VALUES (?, ?)", (source, int(time.time())))

    def get(self, source: str, key: str) -> tuple[str, Any] | None:
        row = self.db.execute("SELECT hash, data FROM items WHERE source=? AND key=?", (source, key)).fetchone()
        return (row[0], json.loads(row[1])) if row else None

    def put(self, source: str, key: str, value: Any) -> None:
        self.db.execute(
            """INSERT INTO items VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(source, key) DO UPDATE SET hash=excluded.hash, data=excluded.data""",
            (source, key, digest(value), canonical(value), int(time.time())),
        )

    def flag(self, name: str) -> tuple[str, int] | None:
        row = self.db.execute("SELECT value, at FROM flags WHERE name=?", (name,)).fetchone()
        return (row[0], row[1]) if row else None

    def set_flag(self, name: str, value: str = "1") -> None:
        self.db.execute("INSERT OR REPLACE INTO flags VALUES (?, ?, ?)", (name, value, int(time.time())))

    def clear_flag(self, name: str) -> None:
        self.db.execute("DELETE FROM flags WHERE name=?", (name,))

    def commit(self) -> None:
        self.db.commit()


def diff_new(state: State, source: str, records: Iterable[tuple[str, Any]]) -> list[Any]:
    """Store records; return those never seen before (empty on baseline run)."""
    is_baseline = not state.baselined(source)
    fresh = []
    for key, value in records:
        if state.get(source, key) is None and not is_baseline:
            fresh.append(value)
        state.put(source, key, value)
    state.mark_baselined(source)
    return fresh


# ------------------------------------------------------------------------------ Ed

def ed_units(cfg: dict) -> list[dict]:
    units = as_list(run_json(["edstem", "units", "--json"]))
    wanted = cfg.get("units", "auto")
    if wanted != "auto":
        wanted_set = {str(w).lower() for w in wanted}
        units = [u for u in units if str(u.get("id")).lower() in wanted_set
                 or any(str(u.get("code", "")).lower().startswith(w) for w in wanted_set)]
    return [u for u in units if u.get("status", "active") == "active"]


def short_code(unit: dict) -> str:
    code = str(unit.get("code") or unit.get("name") or unit.get("id"))
    return code.split()[0] if code else "Ed"


def role_of(detail: Any) -> str | None:
    """The poster's course role when it is staff (tutor, admin, …), else None."""
    if not isinstance(detail, dict):
        return None
    role = ((detail.get("users") or {}).get(str(detail.get("userId")), {}) or {}).get("courseRole")
    return role if role and role != "student" else None


def check_ed(cfg: dict, state: State, tz: ZoneInfo) -> list[str]:
    region = cfg.get("region", "au")
    lines: list[str] = []
    units = ed_units(cfg)
    state.set_flag("ed:unit_codes", json.dumps({str(u["id"]): short_code(u) for u in units}))
    for unit in units:
        uid, code = unit["id"], short_code(unit)
        threads = as_list(run_json(["edstem", "threads", "list", str(uid),
                                    "--limit", str(cfg.get("threads_limit", 30)), "--json"]))
        records = [(str(t["id"]), {k: t.get(k) for k in ("id", "number", "title", "type", "category", "subcategory", "courseId", "createdAt")})
                   for t in threads if "id" in t]
        for t in diff_new(state, f"ed:threads:{uid}", records):
            icon = "📢" if t.get("type") == "announcement" else ("❓" if t.get("type") == "question" else "💬")
            url = ED_WEB.format(region=region, course=t.get("courseId") or uid, thread=t["id"])
            cat = " / ".join(x for x in (t.get("category"), t.get("subcategory")) if x)
            body, author, detail = "", "", None
            try:
                detail = run_json(["edstem", "threads", "show", str(t["id"]), "--include-html", "--json"])
                if isinstance(detail, dict):
                    body = detail.get("document") or ""
                    user = (detail.get("users") or {}).get(str(detail.get("userId")), {})
                    author = user.get("name") or (tr("匿名", "Anonymous") if detail.get("userId") in (None, 0) else "")
                    role = user.get("courseRole")
                    if author and role and role not in ("student",):
                        author += tr(f"（{role}）", f" ({role})")
            except Exception as exc:  # the title alone is still worth sending
                print(f"WARN thread {t['id']} detail: {exc}", file=sys.stderr)
            meta = " · ".join(x for x in (author, cat) if x)
            limit = int(cfg.get("preview_chars", 700)) * (2 if t.get("type") == "announcement" else 1)
            staff = t.get("type") == "announcement" or bool(role_of(detail))
            alarm, hashtags = classify.badge(t.get("title") or "", clean_text(body), staff)
            text = (f'{alarm}{icon} <b>[Ed {esc(code)}]</b> <a href="{url}">#{esc(t.get("number"))} {esc(t.get("title"))}</a>'
                    + hashtags + preview(body, limit, meta))
            srcs = []
            if cfg.get("images", True) and isinstance(detail, dict):
                srcs = [html.unescape(x) for x in re.findall(r'<image[^>]*src="([^"]+)"', detail.get("content") or "")]
            queue_post(text, srcs, lines)

        if cfg.get("lessons", True):
            lessons = as_list(run_json(["edstem", "lessons", "list", str(uid), "--json"]))
            records = [(str(l["id"]), {k: l.get(k) for k in ("id", "title", "moduleName", "dueAt", "availableAt",
                                                             "status", "state")})
                       for l in lessons if "id" in l]
            for l in diff_new(state, f"ed:lessons:{uid}", records):
                url = ED_LESSON_WEB.format(region=region, course=uid, lesson=l["id"])
                due = tr("  ⏰ 截止 ", "  ⏰ due ") + fmt_time(l.get("dueAt"), tz) if l.get("dueAt") else ""
                lines.append(f'📘 <b>[Ed {esc(code)}]</b> ' + tr("新 Lesson：", "New lesson: ")
                             + f'<a href="{url}">{esc(l.get("title"))}</a>{due}')
    return lines


# -------------------------------------------------------------------------- Moodle

def fmt_time(value: Any, tz: ZoneInfo) -> str:
    try:
        if isinstance(value, (int, float)):
            dt = datetime.fromtimestamp(value, tz)
        else:
            dt = datetime.fromisoformat(str(value).replace("Z", "+00:00")).astimezone(tz)
        return dt.strftime("%m-%d %a %H:%M")
    except Exception:
        return str(value)


def due_epoch(item: dict) -> int | None:
    value = first(item, "due_at", "dueAt", "timestamp")
    if isinstance(value, (int, float)):
        return int(value)
    text = first(item, "due")
    if text:
        try:
            return int(datetime.fromisoformat(str(text).replace("Z", "+00:00")).timestamp())
        except ValueError:
            return None
    return None


def moodle_link(base: str, item: dict) -> str | None:
    url = first(item, "url", "action_url", "link")
    if url:
        return str(url)
    mod, cmid = item.get("type"), first(item, "activity_id", "cmid")
    if mod and cmid:
        return f"{base}/mod/{mod}/view.php?id={cmid}"
    return None


def link(text: str, url: str | None) -> str:
    return f'<a href="{esc(url)}">{esc(text)}</a>' if url else esc(text)


def unit_short(value: Any) -> str | None:
    """'ABC1001 - Semester 1 2026' -> 'ABC1001'."""
    return str(value).split()[0] if value else None


def walk(value: Any, ctx: dict | None = None) -> Iterable[tuple[dict, dict]]:
    """Yield (record, context) for every dict, carrying the nearest unit info."""
    ctx = ctx or {}
    if isinstance(value, dict):
        unit = unit_short(first(value, "unit_code", "code", "course_shortname", "shortname", "course_name", "unit_name"))
        here = {**ctx, "unit": unit} if unit else ctx
        yield value, here
        for child in value.values():
            yield from walk(child, here)
    elif isinstance(value, list):
        for child in value:
            yield from walk(child, ctx)


def submission_status(item: dict) -> tuple[bool, str]:
    """(done, warning) for a due item; only reads the activity page."""
    cmid = first(item, "activity_id", "cmid")
    if not cmid:
        return False, ""
    try:
        detail = run_json(["moodle", "activities", "show", str(cmid), "--json"], timeout_seconds=90)
    except Exception as exc:
        print(f"WARN submission status {cmid}: {exc}", file=sys.stderr)
        return False, ""
    a = detail.get("item", detail) if isinstance(detail, dict) else {}
    state_ = str(a.get("submission_state") or "").lower()
    text = str(a.get("submission_status") or "")
    if state_ == "submitted" or text.lower().startswith("submitted"):
        return True, ""
    if state_ == "draft" or "draft" in text.lower():
        return False, tr("只保存了草稿，还没点最终提交（Submit assignment）", "Only a draft is saved: press “Submit assignment” to hand it in")
    if a.get("type") == "assign" or "submission" in text.lower():
        return False, tr("还没有提交", "Not submitted yet")
    if a.get("completion") in (1, 2):
        return True, ""
    if a.get("type") == "quiz":
        return False, tr("还没有完成", "Not completed yet")
    return False, ""


MATERIAL_SKIP = {"forum", "label"}
FILE_TYPES = {"resource", "folder"}  # activities whose files are downloaded and sent to Telegram
RECORDING_RE = re.compile(r"record|panopto|echo ?360|lecture (?:video|capture)|\bvideo", re.I)
FILES_DIR = paths.FILES
FILE_LIMIT = 45 * 1024 * 1024  # Telegram bots may upload up to 50 MB
FILE_QUEUE: list[tuple[str, list[Path], str]] = []  # (caption, files, fallback text)


def week_of(section: str | None) -> str | None:
    """'Week 2 - Gates and Circuits' → 'Week 2'; other section names are kept short."""
    if not section:
        return None
    m = re.search(r"\bweek\s*(\d{1,2})\b", section, re.I)
    if m:
        return f"Week {int(m.group(1))}"
    name = re.split(r"\s+[-–:]\s+", section.strip())[0]
    return name[:30] or None


def hashtag(text: str) -> str:
    return "#" + re.sub(r"\W+", "", text)


def unit_sections(uid: Any) -> dict[str, str]:
    try:
        data = run_json(["moodle", "units", "show", str(uid), "--json"], timeout_seconds=90)
    except AuthFailure:
        raise
    except Exception as exc:
        print(f"WARN sections {uid}: {exc}", file=sys.stderr)
        return {}
    secs = data.get("sections") if isinstance(data, dict) else None
    return {str(x.get("id")): str(x.get("name") or "") for x in secs or [] if isinstance(x, dict)}


def download_files(cmid: Any, dest: Path) -> list[Path]:
    """Save an activity's files under dest (read-only on Moodle); returns the files written or already there."""
    dest.mkdir(parents=True, exist_ok=True)
    try:
        res = run_json(["moodle", "download", str(cmid), "--to", str(dest), "--json"], timeout_seconds=300)
    except AuthFailure:
        raise
    except Exception as exc:
        print(f"WARN download {cmid}: {exc}", file=sys.stderr)
        return []
    paths = []
    for f in (res.get("files") or []) + (res.get("skipped") or []) if isinstance(res, dict) else []:
        p = Path(str(f.get("file_path") or f.get("path") or "")) if isinstance(f, dict) else None
        if p and p.is_file():
            paths.append(p)
    return paths


def check_materials(cfg: dict, state: State, base: str) -> list[str]:
    """New activities / resources on Moodle unit pages (checked every `materials_minutes`).

    Each push names its week (from the section title); new lecture recordings are called out;
    files of new resources are archived as files/<UNIT>/<Week N>/ and sent to Telegram as documents.
    """
    last = state.flag("moodle:materials_at")
    if last and time.time() - last[1] < cfg.get("materials_minutes", 30) * 60:
        return []
    state.set_flag("moodle:materials_at")
    lines = []
    units = as_list(run_json(["moodle", "units", "--json"]))
    state.set_flag("moodle:unit_ids", json.dumps({str(u.get("id")): unit_short(u.get("code") or u.get("name"))
                                                  for u in units if u.get("id")}))
    for unit in units:
        uid, code = unit.get("id"), unit_short(unit.get("code") or unit.get("name"))
        if not uid:
            continue
        acts = as_list(run_json(["moodle", "activities", "list", str(uid), "--json"], timeout_seconds=120))
        records = [(str(a["id"]), {"id": a["id"], "name": a.get("name"), "type": a.get("type")})
                   for a in acts if a.get("id") and a.get("type") not in MATERIAL_SKIP]
        section_of = {str(a["id"]): str(a.get("section_id")) for a in acts if a.get("id")}
        fresh = diff_new(state, f"moodle:materials:{uid}", records)
        if not fresh:
            continue
        sections = unit_sections(uid)
        if len(fresh) > 8:  # a whole section unhid at once: summarise
            weeks = sorted({w for w in (week_of(sections.get(section_of.get(str(a["id"])))) for a in fresh) if w})
            where = esc(i18n.sep().join(weeks) + " ") if weeks else ""
            lines.append(f'📎 <b>[Moodle {esc(code)}]</b> {where}' + tr(f"新增 {len(fresh)} 项内容：", f"{len(fresh)} new items: ")
                         + i18n.sep().join(esc(a["name"]) for a in fresh[:6]) + " …")
            continue
        for a in fresh:
            url = f"{base}/mod/{a['type']}/view.php?id={a['id']}"
            week = week_of(sections.get(section_of.get(str(a["id"]))))
            where = f"{esc(week)} · " if week else ""
            name = a.get("name") or tr("未命名", "Untitled")
            if RECORDING_RE.search(f"{name} {a.get('type')}") and a.get("type") not in ("assign", "quiz"):
                lines.append(f'🎬 <b>[Moodle {esc(code)}]</b> {where}' + tr("新录播：", "New recording: ") + link(name, url))
                continue
            text = f'📎 <b>[Moodle {esc(code)}]</b> {where}' + tr("新内容：", "New: ") + f'{link(name, url)}  <i>{esc(a.get("type"))}</i>'
            if cfg.get("files", True) and a.get("type") in FILE_TYPES:
                folder = FILES_DIR / str(code) / (re.sub(r"[^\w .-]", "_", week) if week else "Other")
                files = download_files(a["id"], folder)
                if files:
                    tags = " ".join(hashtag(t) for t in (code, week) if t)
                    FILE_QUEUE.append((f"{text}\n{tags}", files, text))
                    continue
            lines.append(text)
    return lines


def check_submissions(cfg: dict, state: State, records: list[tuple[str, dict]], now: int) -> None:
    """Read the real Moodle submission status of tasks due soon (hourly per task), for /due and briefings."""
    window = cfg.get("submission_hours", 72) * 3600
    for key, d in records:
        epoch = due_epoch(d)
        if not epoch or not (now - 6 * 3600 < epoch < now + window):
            continue
        old = state.get("moodle:subs", key)
        if old and old[1].get("done"):
            continue  # submitted stays submitted
        if old and now - int(old[1].get("at", 0)) < 3600:
            continue
        done, status = submission_status(d)
        state.put("moodle:subs", key, {"done": done, "status": status, "at": now})


def check_moodle(cfg: dict, state: State, tz: ZoneInfo) -> list[str]:
    base = str(cfg.get("base_url", "https://learning.monash.edu")).rstrip("/")
    media.MOODLE_HOST = urllib.parse.urlparse(base).hostname or media.MOODLE_HOST
    lines: list[str] = []
    now = int(time.time())

    if cfg.get("keepalive", True):
        try:
            run_json(["moodle", "auth", "keepalive", "--json"], timeout_seconds=60)
        except AuthFailure:
            raise
        except Exception as exc:  # keepalive problems are reported by the real calls
            print(f"WARN moodle keepalive: {exc}", file=sys.stderr)

    # Deadlines --------------------------------------------------------------
    due_items, complete = due_list(cfg.get("due_days", 30))
    open_ids = {str(first(d, "id", "activity_id")) for d in due_items}
    if not complete:  # a task missing from a cut-off list may still be open: keep what was open before
        print(f"WARN moodle due: list cut off at {len(due_items)} rows", file=sys.stderr)
        before = state.flag("moodle:due_open")
        open_ids |= set(json.loads(before[0])) if before else set()
    state.set_flag("moodle:due_open", json.dumps(sorted(open_ids)))
    records = []
    for d in due_items:
        key = str(first(d, "id", "activity_id", default=digest(d)))
        records.append((key, {k: d.get(k) for k in ("id", "activity_id", "name", "type", "unit_code", "unit_id", "due", "due_at", "url")}))
    for d in diff_new(state, "moodle:due", records):
        lines.append(f'🗓 <b>[Moodle {esc(unit_short(d.get("unit_code")) or "")}]</b> ' + tr("新任务：", "New task: ")
                     + f'{link(d.get("name") or tr("未命名", "Untitled"), moodle_link(base, d))}  ⏰ {esc(fmt_time(due_epoch(d), tz))}')

    check_submissions(cfg, state, records, now)

    for key, d in records:
        epoch = due_epoch(d)
        if not epoch or epoch < now:
            continue
        hours_left = (epoch - now) / 3600
        for threshold in sorted(cfg.get("reminder_hours", [72, 24, 3])):
            if hours_left <= threshold:
                flag = f"remind:{key}:{epoch}:{threshold}"
                if state.flag(flag) is None:
                    # also silence larger thresholds so we never send stale reminders
                    for t in cfg.get("reminder_hours", []):
                        if t >= threshold:
                            state.set_flag(f"remind:{key}:{epoch}:{t}")
                    left = (tr(f"{int(hours_left)} 小时", f"{int(hours_left)} h") if hours_left >= 1
                            else tr(f"{int(hours_left * 60)} 分钟", f"{int(hours_left * 60)} min"))
                    done, status = submission_status(d)
                    if done:
                        break  # already submitted / completed: stay quiet
                    warn = "⚠️ " if threshold <= 24 and status else "⏰ "
                    when = esc(fmt_time(epoch, tz))
                    lines.append(f'{warn}<b>[Moodle {esc(unit_short(d.get("unit_code")) or "")}]</b> '
                                 + tr(f"还剩 {left}：", f"{left} left: ")
                                 + link(d.get("name") or tr("未命名", "Untitled"), moodle_link(base, d))
                                 + tr(f"（{when}）", f" ({when})")
                                 + (f"\n<b>{esc(status)}</b>" if status else ""))
                break

    # Announcements ------------------------------------------------------------
    if cfg.get("news", True):
        records, posted = [], {}
        for n in as_list(run_json(NEWS_CMD)):
            rid = first(n, "id", "discussion_id")
            title = first(n, "name", "subject", "title")
            if rid and title:
                post = n.get("post") if isinstance(n.get("post"), dict) else {}
                author = (post.get("author") or {}).get("name") if isinstance(post.get("author"), dict) else None
                records.append((str(rid), {"id": rid, "title": title, "unit": unit_short(first(n, "unit_code", "code")),
                                           "url": first(n, "url", "link"),
                                           "author": author, "body": first(post, "message_text", default=n.get("message_text"))}))
                posted[rid] = post.get("time_created")
        for n in diff_new(state, "moodle:news", records):
            if isinstance(posted[n["id"]], int) and 0 < posted[n["id"]] < now - cfg.get("news_max_age", NEWS_MAX_AGE):
                continue  # stored above, not pushed
            url = n.get("url") or f"{base}/mod/forum/discuss.php?d={n['id']}"
            body = n.get("body") or ""
            alarm, hashtags = classify.badge(n["title"], clean_text(media.MOODLE_IMAGE_RE.sub("", body)))
            text = (f'{alarm}📣 <b>[Moodle {esc(n.get("unit") or "")}]</b> ' + tr("公告：", "Announcement: ") + f'{link(n["title"], url)}{hashtags}'
                    + preview(media.MOODLE_IMAGE_RE.sub("", body),
                              int(cfg.get("preview_chars", 700)) * 2, n.get("author") or ""))
            queue_post(text, media.moodle_post_images(body) if cfg.get("images", True) else [], lines)

    # Grades -------------------------------------------------------------------
    if cfg.get("grades", True):
        payload = grade_reports()
        records, seen_keys = [], {}
        for rec, ctx in walk(payload):
            name, grade = rec.get("name"), rec.get("grade")
            if name and grade is not None and "items" not in rec:
                key = f"{ctx.get('unit')}|{name}"
                seen_keys[key] = seen_keys.get(key, 0) + 1
                if seen_keys[key] > 1:  # same name twice in one unit (e.g. per-category totals): keep both
                    key = f"{key}|#{seen_keys[key]}"
                records.append((key, {"unit": ctx.get("unit"), "name": name, "grade": grade,
                                      "range": rec.get("range"), "percentage": rec.get("percentage"),
                                      "url": rec.get("url")}))
        baseline = not state.baselined("moodle:grades")
        graded_units: set[str] = set()
        for key, g in records:
            old = state.get("moodle:grades", key)
            graded = str(g["grade"]).strip() not in ("", "-", "–", "None")
            if not baseline and graded and (old is None or old[1].get("grade") != g["grade"]):
                extra = " ".join(str(x) for x in (g.get("range") and f"/ {g['range']}", g.get("percentage")) if x)
                lines.append(f'🎓 <b>[Moodle {esc(g.get("unit") or "")}]</b> ' + tr("出分：", "Graded: ") + f'{link(g["name"], g.get("url"))} → '
                             f'<b>{esc(g["grade"])}</b> {esc(extra)}')
                graded_units.add(str(g.get("unit")))
            state.put("moodle:grades", key, g)
        state.mark_baselined("moodle:grades")
        if graded_units:
            import digest as digest_mod  # module; `digest` here is the hashing helper
            outlook = {o["unit"]: o for o in digest_mod.pass_outlook(state, cfg.get("grade_weights") or {})}
            units, wam = digest_mod.grade_summary(state, cfg.get("grade_weights") or {})
            for u in units:
                if u["unit"] not in graded_units:
                    continue
                if u["unit"] in outlook:
                    lines.append(digest_mod.fmt_outlook(outlook[u["unit"]], esc))
                elif u["mark"] is not None:
                    lines.append(f"📊 {esc(u['unit'])} " + tr(f"当前 <b>{u['mark']:.1f}%</b>（{esc(u['basis'])}）",
                                                                f"now <b>{u['mark']:.1f}%</b> ({esc(u['basis'])})")
                                 + (tr(" · WAM 估算 ", " · WAM estimate ") + f"<b>{wam:.1f}</b>" if wam is not None else ""))
    if cfg.get("materials", True):
        try:
            lines.extend(check_materials(cfg, state, base))
        except AuthFailure:
            raise
        except Exception as exc:
            print(f"WARN materials: {exc}", file=sys.stderr)
    return lines


# ------------------------------------------------------------------------ Telegram

# Optional extra lock: the Telegram username (without @) that owns TELEGRAM_CHAT_ID.
ALLOWED_TELEGRAM_USERNAME = os.environ.get("TELEGRAM_ALLOWED_USERNAME", "").lstrip("@").lower()
_verified_chat: str | None = None


def err_name(exc: BaseException) -> str:
    """Error type plus HTTP status. Never the message or URL: Telegram URLs contain the bot token."""
    code = getattr(exc, "code", None)
    return f"{type(exc).__name__} {code}" if isinstance(code, int) else type(exc).__name__


def verify_recipient() -> None:
    """Refuse to send anywhere except the owner's private chat (and username, when configured)."""
    global _verified_chat
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        raise RuntimeError("TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID are required")
    if _verified_chat == chat_id:
        return
    url = f"https://api.telegram.org/bot{token}/getChat?chat_id={urllib.parse.quote(chat_id)}"
    try:
        with urllib.request.urlopen(url, timeout=20) as response:
            chat = json.loads(response.read().decode()).get("result") or {}
    except Exception as exc:
        raise RuntimeError(f"Telegram recipient check failed: {err_name(exc)}") from None
    username = str(chat.get("username") or "").lower()
    if chat.get("type") != "private":
        raise RuntimeError(f"Refusing to send: chat {chat_id} is not a private chat")
    if ALLOWED_TELEGRAM_USERNAME and username != ALLOWED_TELEGRAM_USERNAME:
        raise RuntimeError(f"Refusing to send: chat {chat_id} is not the private chat of @{ALLOWED_TELEGRAM_USERNAME}")
    _verified_chat = chat_id


def telegram_send(text: str) -> None:
    verify_recipient()
    try:
        _telegram_post(text, html_mode=True)
    except RuntimeError as exc:
        if "parse" not in str(exc).lower():
            raise
        # malformed markup should never cost us the message: resend as plain text
        plain = html.unescape(re.sub(r"<[^>]+>", "", text))
        _telegram_post(plain, html_mode=False)


def _telegram_post(text: str, html_mode: bool) -> None:
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        raise RuntimeError("TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID are required")
    body = urllib.parse.urlencode({
        "chat_id": chat_id, "text": text[:4096],
        **({"parse_mode": "HTML"} if html_mode else {}),
        "disable_web_page_preview": "true",
    }).encode()
    request = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage", data=body, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            result = json.loads(response.read().decode())
    except urllib.error.HTTPError as exc:  # never print the URL: it contains the token
        detail = exc.read().decode(errors="replace")[:200]
        raise RuntimeError(f"Telegram HTTP {exc.code}: {detail}") from None
    except Exception as exc:
        raise RuntimeError(f"Telegram request failed: {err_name(exc)}") from None
    if not result.get("ok"):
        raise RuntimeError(f"Telegram rejected the message: {result.get('description')}")


POST_QUEUE: list[tuple[str, list[str]]] = []  # (post text, image urls) — sent as one album each
MAX_IMAGES_PER_POST = 10  # Telegram album limit
CAPTION_LIMIT = 1024


def queue_post(text: str, urls: list[str], lines: list[str]) -> None:
    """A post with images goes out as one message (album + caption); others join the text batch."""
    if urls:
        POST_QUEUE.append((text, urls[:MAX_IMAGES_PER_POST]))
    else:
        lines.append(text)


def _plain_len(text: str) -> int:
    return len(html.unescape(re.sub(r"<[^>]+>", "", text)))


def fit_caption(text: str, limit: int = CAPTION_LIMIT) -> str:
    """Shorten the quoted body so the caption fits Telegram's 1024-character limit."""
    if _plain_len(text) <= limit:
        return text
    m = re.search(r"\n<blockquote expandable>(.*)</blockquote>$", text, re.S)
    if not m:
        return html.escape(html.unescape(re.sub(r"<[^>]+>", "", text))[: limit - 1], quote=False) + "…"
    head = text[:m.start()]
    inner = m.group(1)
    meta = ""
    mm = re.match(r"(<i>.*?</i>\n)(.*)$", inner, re.S)
    if mm:
        meta, inner = mm.group(1), mm.group(2)
    room = limit - _plain_len(head) - _plain_len(meta) - 12
    body = html.unescape(inner)
    body = body[:max(room, 0)].rstrip() + tr(" …（全文见链接）", " … (full text at the link)")
    return f"{head}\n<blockquote expandable>{meta}{html.escape(body, quote=False)}</blockquote>"


def _multipart(fields: dict[str, str], files: list[tuple[str, bytes]]) -> tuple[bytes, str]:
    boundary = "----monash" + hashlib.sha1(os.urandom(16)).hexdigest()[:16]
    parts = []
    for name, value in fields.items():
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n'.encode()
                     + value.encode() + b"\r\n")
    for name, data in files:
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"; filename="{name}.jpg"\r\n'
                     f'Content-Type: application/octet-stream\r\n\r\n'.encode() + data + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())
    return b"".join(parts), boundary


def _telegram_media(images: list[bytes], caption: str, html_mode: bool) -> None:
    token, chat_id = os.environ["TELEGRAM_BOT_TOKEN"], os.environ["TELEGRAM_CHAT_ID"]
    extra = {"parse_mode": "HTML"} if html_mode else {}
    if len(images) == 1:
        method = "sendPhoto"
        body, boundary = _multipart({"chat_id": chat_id, "caption": caption, **extra}, [("photo", images[0])])
    else:
        method = "sendMediaGroup"
        media = [{"type": "photo", "media": f"attach://p{i}", **({"caption": caption, **extra} if i == 0 else {})}
                 for i in range(len(images))]
        body, boundary = _multipart({"chat_id": chat_id, "media": json.dumps(media, ensure_ascii=False)},
                                    [(f"p{i}", d) for i, d in enumerate(images)])
    req = urllib.request.Request(f"https://api.telegram.org/bot{token}/{method}", data=body, method="POST",
                                 headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    try:
        with urllib.request.urlopen(req, timeout=90) as response:
            result = json.loads(response.read().decode())
    except urllib.error.HTTPError as exc:  # never print the URL: it contains the token
        raise RuntimeError(f"Telegram {method} HTTP {exc.code}: {exc.read().decode(errors='replace')[:200]}") from None
    if not result.get("ok"):
        raise RuntimeError(f"Telegram rejected the {method}: {result.get('description')}")


def telegram_send_post(images: list[bytes], text: str) -> None:
    """Text + images as a single Telegram message (photo / album with the text as caption)."""
    verify_recipient()
    caption = fit_caption(text)
    try:
        _telegram_media(images, caption, html_mode=True)
    except RuntimeError as exc:
        if "parse" not in str(exc).lower():
            raise
        plain = html.unescape(re.sub(r"<[^>]+>", "", caption))[:CAPTION_LIMIT]
        _telegram_media(images, plain, html_mode=False)


def flush_posts(dry_run: bool) -> int:
    sent = 0
    while POST_QUEUE:
        text, urls = POST_QUEUE[0]  # stays queued until delivered: an outage moves it to the outbox
        if dry_run:
            print(fit_caption(text) + f"\n[album: {len(urls)} image(s)]\n")
            POST_QUEUE.pop(0)
            continue
        images = [d for d in (media.fetch_image(u) for u in urls) if d]
        done = False
        try:
            if images:
                telegram_send_post(images, text)
                sent += 1
                done = True
        except Exception as exc:
            print(f"WARN album: {exc}", file=sys.stderr)
        if not done:
            telegram_send(text + (tr("\n<i>（图片未能加载）</i>", "\n<i>(images could not be loaded)</i>") if urls else ""))  # never lose the text
        POST_QUEUE.pop(0)
    return sent


def telegram_send_document(path: Path, caption: str) -> None:
    verify_recipient()
    token, chat_id = os.environ["TELEGRAM_BOT_TOKEN"], os.environ["TELEGRAM_CHAT_ID"]
    boundary = "----monash" + hashlib.sha1(os.urandom(16)).hexdigest()[:16]
    fname = path.name.replace('"', "'")
    fields = {"chat_id": chat_id, "caption": fit_caption(caption), "parse_mode": "HTML"}
    body = b"".join(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n'.encode() + v.encode() + b"\r\n"
                    for k, v in fields.items())
    body += (f'--{boundary}\r\nContent-Disposition: form-data; name="document"; filename="{fname}"\r\n'
             f'Content-Type: application/octet-stream\r\n\r\n').encode() + path.read_bytes() + f"\r\n--{boundary}--\r\n".encode()
    req = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendDocument", data=body, method="POST",
                                 headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    try:
        with urllib.request.urlopen(req, timeout=180) as response:
            result = json.loads(response.read().decode())
    except urllib.error.HTTPError as exc:  # never print the URL: it contains the token
        raise RuntimeError(f"Telegram sendDocument HTTP {exc.code}: {exc.read().decode(errors='replace')[:200]}") from None
    if not result.get("ok"):
        raise RuntimeError(f"Telegram rejected the document: {result.get('description')}")


def flush_files(dry_run: bool) -> int:
    """New Moodle files go out as Telegram documents (caption = the usual push line + #unit #week)."""
    sent = 0
    while FILE_QUEUE:
        caption, files, fallback = FILE_QUEUE[0]  # stays queued until delivered (see flush_posts)
        small = [f for f in files if f.exists() and f.stat().st_size <= FILE_LIMIT]
        if dry_run:
            print(caption + f"\n[files: {', '.join(f.name for f in files)}]\n")
            FILE_QUEUE.pop(0)
            continue
        try:
            for i, f in enumerate(small):
                telegram_send_document(f, caption if i == 0 else f"📄 {esc(f.name)}")
                sent += 1
            if len(small) < len(files):
                big = len(files) - len(small)
                telegram_send(fallback + tr(f"\n<i>（{big} 个文件超过 45 MB，请到 Moodle 下载）</i>",
                                            f"\n<i>({big} file(s) over 45 MB: download them from Moodle)</i>"))
            elif not small:
                telegram_send(fallback)
        except Exception as exc:
            print(f"WARN document: {exc}", file=sys.stderr)
            telegram_send(fallback + tr("\n<i>（文件发送失败，请到 Moodle 下载）</i>", "\n<i>(sending the file failed: download it from Moodle)</i>"))
        FILE_QUEUE.pop(0)
    return sent


def split_message(text: str, limit: int = 3900) -> list[str]:
    """Telegram caps a message at 4096 chars: cut on line breaks (tags stay within a line), never send empty parts."""
    parts, cur = [], ""
    units, buf = [], None  # a <blockquote>…</blockquote> stays in one message (a cut breaks the markup)
    for line in text.split("\n"):
        if buf is not None:
            buf.append(line)
            if "</blockquote>" in line:
                units.append("\n".join(buf)); buf = None
        elif line.startswith("<blockquote") and "</blockquote>" not in line:
            buf = [line]
        else:
            units.append(line)
    if buf is not None:
        units.append("\n".join(buf))
    for line in units:
        while len(line) > limit:  # a single overlong line: hard cut
            if cur:
                parts.append(cur)
                cur = ""
            parts.append(line[:limit])
            line = line[limit:]
        if cur and len(cur) + 1 + len(line) > limit:
            parts.append(cur)
            cur = line
        else:
            cur = f"{cur}\n{line}" if cur else line
    parts.append(cur)
    return [p for p in parts if p.strip()] or [tr("（没有内容）", "(empty)")]


def make_chunks(header: str, lines: list[str]) -> list[str]:
    chunk = header
    chunks = []
    for line in lines:
        if len(chunk) + len(line) + 2 > 3900 and chunk.strip():  # never flush an empty header on its own
            chunks.append(chunk)
            chunk = header + tr(" (续)", " (cont.)")
        chunk += "\n\n" + line
    chunks.append(chunk)
    out = []
    for c in [c.strip() for c in chunks if c.strip()]:
        out += split_message(c) if len(c) > 3900 else [c]  # one overlong item: split, never truncate
    return out


def send_chunks(header: str, lines: list[str], dry_run: bool) -> None:
    for c in make_chunks(header, lines):
        if dry_run:
            print(c)
        else:
            telegram_send(c)


# ---------------------------------------------------------------------------- main

REMIND_FLAG = "remind:hours"
OUTBOX_FLAG = "outbox"  # messages a failed send left behind; delivered first on the next run


def parse_remind(args: list[str]) -> list[int]:
    """'7 3 1' → [168, 72, 24]; '12h' means hours. 1 hour … 14 days, at most 5 values."""
    hours = set()
    for a in args:
        m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([dh天小时]*)", a.strip().lower())
        if not m:
            raise ValueError(tr(f"看不懂“{a}”：用天数（如 3）或小时（如 12h）", f"Can't read “{a}”: use days (e.g. 3) or hours (e.g. 12h)"))
        n = float(m.group(1)) * (1 if m.group(2) in ("h", "小时") else 24)
        if not 1 <= n <= 14 * 24:
            raise ValueError(tr("每个提醒要在 1 小时到 14 天之间", "Each reminder must be between 1 hour and 14 days"))
        hours.add(int(round(n)))
    if not hours or len(hours) > 5:
        raise ValueError(tr("给 1 到 5 个提醒时间", "Give 1 to 5 reminder times"))
    return sorted(hours, reverse=True)


def remind_file(state) -> Path | None:
    """/remind is kept in a small file next to the database, so the bot can save it even while a
    monitor run holds the database's write lock (sqlite allows one writer at a time)."""
    p = getattr(state, "path", None)
    return Path(p).parent / "remind.json" if p else None


def custom_reminders(state) -> list[int] | None:
    f = remind_file(state)
    if f is not None and f.exists():
        try:
            hours = json.loads(f.read_text(encoding="utf-8")).get("hours")
            return [int(h) for h in hours] if hours else None
        except Exception:
            return None
    flag = state.flag(REMIND_FLAG)  # older setting kept in the database
    if flag:
        try:
            return [int(h) for h in json.loads(flag[0])]
        except Exception:
            return None
    return None


def save_reminders(state, hours: list[int] | None) -> None:
    """None restores the config default."""
    f = remind_file(state)
    tmp = f.with_suffix(".tmp")
    tmp.write_text(json.dumps({"hours": hours}), encoding="utf-8")
    os.replace(tmp, f)


def reminder_hours(state: "State", cfg: dict) -> list[int]:
    return custom_reminders(state) or list(cfg["moodle"].get("reminder_hours", [72, 24, 3]))


def apply_reminders(state: "State", cfg: dict) -> None:
    """A /remind choice overrides the config for Moodle and OnTrack reminders."""
    hours = custom_reminders(state)
    if hours:
        cfg["moodle"]["reminder_hours"] = hours
        cfg["ontrack"]["reminder_hours"] = hours


def configure_sites(cfg: dict, state: "State") -> None:
    """Remember the configured Moodle site and Ed region for links built later (briefings, /due, ICS)
    and for which host may receive the Moodle cookie."""
    base = str(cfg["moodle"].get("base_url", "https://learning.monash.edu")).rstrip("/")
    media.MOODLE_HOST = urllib.parse.urlparse(base).hostname or media.MOODLE_HOST
    for name, value in (("moodle:base_url", base), ("ed:region", str(cfg["ed"].get("region", "au")))):
        if (state.flag(name) or (None,))[0] != value:
            state.set_flag(name, value)
    state.commit()


def monitor(config_path: Path, database_path: Path, dry_run: bool = False, only: str | None = None) -> int:
    cfg = load_config(config_path)
    tz = ZoneInfo(cfg["timezone"])
    state = State(database_path)
    apply_reminders(state, cfg)
    configure_sites(cfg, state)
    first_run = state.flag("online") is None
    lines: list[str] = []
    alerts: list[str] = []
    pending_flags: list[str] = []  # set only after the alert was actually delivered
    failures = 0

    def check_health(section: dict, state: State, tz: ZoneInfo) -> list[str]:
        import health
        return health.check_server(section, state, esc)

    def check_ontrack(section: dict, state: State, tz: ZoneInfo) -> list[str]:
        import ontrack
        return ontrack.check_ontrack(section, state, tz, esc)

    def check_codes(section: dict, state: State, tz: ZoneInfo) -> list[str]:
        import codes
        units = ed_units({**cfg["ed"]}) if cfg["ed"].get("enabled", True) else []
        return codes.check_codes({**section, "moodle": cfg["moodle"].get("enabled", True)}, state, tz, run_json, units, esc)

    def check_exams(section: dict, state: State, tz: ZoneInfo) -> list[str]:
        import portal
        return portal.check_exams(section, state, tz, esc)

    checks = [("ed", check_ed), ("moodle", check_moodle), ("codes", check_codes),
              ("ontrack", check_ontrack), ("exams", check_exams), ("health", check_health)]
    for ext in extensions.active(DEFAULT_CONFIG):
        if hasattr(ext, "check"):
            checks.append((ext.NAME, lambda section, state, tz, ext=ext: ext.check(
                section, state, tz, run_json=run_json, esc=esc, dry_run=dry_run) or []))
    for name, fn in checks:
        section = cfg.get(name, {})
        if not section.get("enabled", True) or (only and only != name):
            continue
        pq, fq = len(POST_QUEUE), len(FILE_QUEUE)
        try:
            section = {"preview_chars": cfg["preview_chars"], **section}
            lines.extend(fn(section, state, tz))
            state.clear_flag(f"failing:{name}")
            state.commit()
            if state.flag(f"error:{name}"):
                state.clear_flag(f"error:{name}")
                state.commit()  # commit now: a later check's rollback must not resurrect the flag
                alerts.append(tr(f"✅ {name.capitalize()} 已恢复正常", f"✅ {name.capitalize()} is working again"))
            print(f"OK: {name}")
        except Exception as exc:
            state.db.rollback()
            del POST_QUEUE[pq:], FILE_QUEUE[fq:]  # its albums/files were rolled back with it: re-queued next run
            failures += 1
            print(f"ERROR: {name}: {exc}", file=sys.stderr)
            since = state.flag(f"failing:{name}")
            if since is None:
                state.set_flag(f"failing:{name}")
                state.commit()
            down = time.time() - since[1] if since else 0
            if is_temporary(exc) and down < cfg["outage_minutes"] * 60:
                continue  # nothing is lost: the next run reads what this one missed
            prev = state.flag(f"error:{name}")
            if prev is None or time.time() - prev[1] > cfg["error_alert_hours"] * 3600:
                before = len(alerts)
                if type(exc).__name__ == "OnTrackAuthError":
                    # OnTrack self-renews from a saved Okta session, so only speak up when the
                    # OnTrack token itself is about to expire and nothing can renew it.
                    import ontrack as _ot
                    exp = _ot.refresh_expiry()
                    soon = cfg.get("ontrack", {}).get("relogin_warn_hours", 24)
                    if exp is not None and (exp - datetime.now(exp.tzinfo)) <= timedelta(hours=soon):
                        when = f"{exp.astimezone(tz):%m/%d %H:%M}"
                        alerts.append(tr(f"🔐 <b>OnTrack 登录将于 {when} 过期</b>，服务器没法自己续上。"
                                         "在 Telegram 发 /okta 更新 Okta 登录，或在服务器运行 <code>scripts/ontrack-login.sh</code>",
                                         f"🔐 <b>The OnTrack login expires {when}</b> and the server can't renew it. "
                                         "Send /okta here, or run <code>scripts/ontrack-login.sh</code> on the server"))
                elif type(exc).__name__ == "PortalAuthError":
                    alerts.append(tr("⚠️ 学生门户登录失效，考试表暂时读不到。在服务器运行 <code>scripts/portal-login.sh</code> 重新连接",
                                     "⚠️ The student-portal login has expired, so the exam timetable can't be read. "
                                     "Run <code>scripts/portal-login.sh</code> on the server to reconnect"))
                elif isinstance(exc, AuthFailure):
                    hint = (tr("Ed token 失效：在服务器运行 <code>edstem auth login</code>",
                               "The Ed token stopped working: run <code>edstem auth login</code> on the server") if name == "ed" else
                            tr("Moodle 登录已过期：在服务器运行 <code>scripts/moodle-login.sh</code>",
                               "The Moodle login has expired: run <code>scripts/moodle-login.sh</code> on the server"))
                    alerts.append(f"⚠️ {hint}")
                elif is_temporary(exc):
                    mins = max(1, int(down // 60))  # 0 only when outage_minutes is 0
                    alerts.append(tr(f"⚠️ {name.capitalize()} 已经约 {mins} 分钟读不到（对方网站慢或网络不通）。"
                                     "会继续自动重试，恢复后通知你。",
                                     f"⚠️ {name.capitalize()} has been unreachable for about {mins} min (slow site or no network). "
                                     "The bot keeps retrying and will tell you when it's back.")
                                  + f"\n<code>{esc(str(exc)[:200])}</code>")
                else:
                    alerts.append(f"⚠️ {name.capitalize()} " + tr("检查失败：", "check failed: ") + f"<code>{esc(str(exc)[:300])}</code>")
                if len(alerts) > before:  # only a failure we told the user about earns a "recovered" note
                    pending_flags.append(f"error:{name}")

    if cfg["calendar"].get("enabled", True) and not dry_run and not only:
        try:
            refresh_calendar(cfg, state, tz)
        except Exception as exc:  # never let the feed break notifications
            print(f"WARN calendar: {exc}", file=sys.stderr)

    now = datetime.now(tz).strftime("%Y-%m-%d %H:%M")
    # Everything to send, in order. The checks already marked these items as seen, so whatever a failed
    # send leaves behind (Telegram down, a message rejected) is kept in the outbox and goes out first
    # next run instead of being lost.
    try:
        jobs = [("text", t) for t in json.loads((state.flag(OUTBOX_FLAG) or ("[]",))[0])]
    except Exception:
        jobs = []
    if lines:
        jobs += [("text", c) for c in make_chunks(tr("📚 <b>Monash 更新</b>", "📚 <b>Monash updates</b>") + f"  <i>{now}</i>", lines)]
    jobs += [("posts", ""), ("files", "")]
    if alerts:
        jobs += [("text", c) for c in make_chunks(tr("🛠 <b>Monash 推送状态</b>", "🛠 <b>Monash bot status</b>"), alerts)]
    try:
        if first_run and not dry_run:
            telegram_send(tr("🤖 <b>Monash 推送已上线</b>\n已记录当前 Ed / Moodle 状态作为基线，之后有新帖子、公告、作业、出分或截止提醒会推送到这里。",
                             "🤖 <b>Monash bot is online</b>\nThe current Ed / Moodle state is saved as a baseline; new posts, "
                             "announcements, tasks, grades and deadline reminders will show up here.") + f"\n<i>{now}</i>")
            state.set_flag("online")
            state.commit()
        while jobs:
            kind, text = jobs[0]
            if kind == "posts":
                flush_posts(dry_run)
            elif kind == "files":
                flush_files(dry_run)
            elif dry_run:
                print(text)
            else:
                telegram_send(text)
            jobs.pop(0)
        if not dry_run:
            for flag in pending_flags:
                state.set_flag(flag)
            state.clear_flag(OUTBOX_FLAG)
            state.commit()
    except Exception as exc:
        print(f"ERROR: telegram: {exc}", file=sys.stderr)
        if not dry_run:
            rest = [t for k, t in jobs if k == "text"]
            rest += [t + tr("\n<i>（图片未能加载，请去原帖查看）</i>", "\n<i>(images could not be sent: see the original post)</i>")
                     for t, _ in POST_QUEUE]
            rest += [fb + tr("\n<i>（文件请到 Moodle 下载）</i>", "\n<i>(download the file from Moodle)</i>")
                     for _, _, fb in FILE_QUEUE]
            POST_QUEUE.clear()
            FILE_QUEUE.clear()
            try:
                for flag in pending_flags:  # their alerts are in the outbox now
                    state.set_flag(flag)
                state.set_flag(OUTBOX_FLAG, json.dumps(rest[-200:], ensure_ascii=False))
                state.commit()
            except Exception as exc2:
                print(f"ERROR: outbox: {exc2}", file=sys.stderr)
        return 1
    print(f"done: {len(lines)} update(s), {len(alerts)} alert(s)")
    return 1 if failures else 0


def calendar_token() -> str:
    path = paths.SECRETS / "calendar.token"
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        import secrets as _secrets
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write(_secrets.token_hex(16) + "\n")
    return path.read_text().strip()


def refresh_calendar(cfg: dict, state: State, tz: ZoneInfo) -> Path:
    import digest as digest_mod
    content = digest_mod.build_ics(state, tz, extensions.events(cfg, state, tz))
    path = Path(cfg["calendar"]["dir"]) / f"{calendar_token()}.ics"
    if digest_mod.write_ics(path, content):
        print(f"calendar updated: {content.count('BEGIN:VEVENT')} events")
    return path


def send_briefing(config_path: Path, database_path: Path, kind: str, dry_run: bool) -> int:
    import digest as digest_mod
    cfg = load_config(config_path)
    tz = ZoneInfo(cfg["timezone"])
    state = State(database_path)
    notes, live_due = [], None
    try:  # fresh Moodle list so finished tasks drop out of the briefing
        live_due, complete = due_list(9)
        if not complete:
            live_due = None  # can't tell what is finished: use the last check's list instead
    except Exception as exc:
        notes.append(tr(f"ℹ️ Moodle 暂时读取失败（{type(exc).__name__}），截止列表来自上次检查",
                        f"ℹ️ Moodle could not be read just now ({type(exc).__name__}); deadlines are from the last check"))
    if kind == "daily":
        try:
            import health
            notes.append(health.login_line(health.login_status(run_json), esc))
        except Exception as exc:
            notes.append(tr(f"登录状态检查失败（{type(exc).__name__}）", f"Login check failed ({type(exc).__name__})"))
    text = digest_mod.briefing(kind, state, tz, esc, live_due, notes, cfg["moodle"].get("grade_weights") or {}, cfg["codes"],
                               extensions.briefing(kind, cfg, state, tz, esc))
    for part in split_message(text):  # the weekly briefing can pass Telegram's 4096-character limit
        if dry_run:
            print(part)
        else:
            telegram_send(part)
    print(f"briefing sent: {kind}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--dry-run", action="store_true", help="print instead of sending to Telegram")
    parser.add_argument("--only", choices=["ed", "moodle", "codes", "ontrack", "exams", "health",
                                                 *(m.NAME for m in extensions.active(DEFAULT_CONFIG) if hasattr(m, "check"))])
    parser.add_argument("--test-telegram", action="store_true", help="send a test message and exit")
    parser.add_argument("--sample", action="store_true", help="send the newest Ed thread / Moodle notice as a format sample")
    parser.add_argument("--briefing", choices=["daily", "weekly"], help="send the daily / weekly briefing and exit")
    parser.add_argument("--calendar", action="store_true", help="rebuild the calendar feed and print its file path")
    args = parser.parse_args()
    if args.test_telegram:
        load_config(args.config)
        telegram_send(tr("✅ Monash 推送测试消息：Telegram 配置正确。", "✅ Monash bot test message: Telegram is set up correctly."))
        print("Telegram OK")
        return 0
    if args.sample:
        return send_sample(args.config)
    if args.briefing:
        return send_briefing(args.config, args.database, args.briefing, args.dry_run)
    if args.calendar:
        cfg = load_config(args.config)
        print(refresh_calendar(cfg, State(args.database), ZoneInfo(cfg["timezone"])))
        return 0
    return monitor(args.config, args.database, args.dry_run, args.only)


def send_sample(config_path: Path) -> int:
    """Render the newest Ed thread and Moodle announcement exactly like real pushes."""
    cfg = load_config(config_path)
    tz = ZoneInfo(cfg["timezone"])
    with tempfile.TemporaryDirectory() as tmp:
        state = State(Path(tmp) / "sample.sqlite3")
        lines: list[str] = []
        ed = {"preview_chars": cfg["preview_chars"], **cfg["ed"], "threads_limit": 1, "lessons": False}
        units = ed_units(ed)[:1]
        if units:
            ed["units"] = [str(units[0]["id"])]
            state.mark_baselined(f"ed:threads:{units[0]['id']}")  # make the newest thread count as new
            lines.extend(check_ed(ed, state, tz))
        news, now_ts = as_list(run_json(NEWS_CMD))[:1], int(time.time())
        if news:
            md = {"preview_chars": cfg["preview_chars"], **cfg["moodle"], "keepalive": False, "grades": False,
                  "due_days": 1, "news_max_age": now_ts}  # the sample shows the newest one however old it is
            state.mark_baselined("moodle:news")
            state.mark_baselined("moodle:due")
            original = run_json
            def limited(cmd, timeout_seconds=120):
                if cmd[:2] == ["moodle", "news"]:
                    return news
                return original(cmd, timeout_seconds)
            globals()["run_json"] = limited
            try:
                lines.extend(l for l in check_moodle(md, state, tz) if l.startswith("📣"))
            finally:
                globals()["run_json"] = original
    send_chunks(tr("🧪 <b>推送格式示例</b>（最新一条，已推送过的不会重复）", "🧪 <b>Format sample</b> (the newest item; it won't be pushed again)"),
                lines or [tr("没有可示例的内容", "Nothing to show")], False)
    print(f"sample sent: {len(lines)} item(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
