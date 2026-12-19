#!/usr/bin/env python3
"""Owner-only Telegram command bot for the Monash monitor.

Long-polls getUpdates and answers a few read-only commands. Messages from any
chat other than the configured private chat (TELEGRAM_CHAT_ID, and the username
in TELEGRAM_ALLOWED_USERNAME when set) are ignored without a reply. Nothing here
changes Moodle, Ed or OnTrack.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import time
import traceback
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))
import monitor  # noqa: E402
import digest  # noqa: E402
import extensions  # noqa: E402
import health  # noqa: E402
import paths  # noqa: E402
from i18n import t as tr  # noqa: E402

CONFIG = paths.CONFIG
DATABASE = paths.DATABASE

COMMAND_TEXT = [  # (command, Chinese, English)
    ("today", "今天和 48 小时内的截止", "Today and deadlines in the next 48 h"),
    ("week", "未来 7 天概览", "The next 7 days"),
    ("due", "接下来的截止日期", "Upcoming deadlines"),
    ("code", "近期的签到码（只提醒，不自动提交）", "Recent attendance codes (reminder only, never submitted)"),
    ("grades", "成绩、WAM 估算和离及格还差多少", "Grades, WAM estimate and what you need to pass"),
    ("exams", "考试时间、地点和倒计时", "Exam times, places and countdown"),
    ("ontrack", "OnTrack 任务进度", "OnTrack task progress"),
    ("remind", "设置截止前几天提醒，如 /remind 3 1", "Set deadline reminders, e.g. /remind 3 1"),
    ("okta", "更新 Okta 登录（用于 OnTrack 自动续期）", "Update the Okta login (renews OnTrack)"),
    ("status", "登录和服务器状态", "Login and server status"),
    ("help", "指令列表", "List commands"),
]


def commands() -> list[tuple[str, str]]:
    own = {c for c, _, _ in COMMAND_TEXT}
    return [(c, tr(zh, en)) for c, zh, en in COMMAND_TEXT] + [
        (c, tr(zh, en)) for c, (zh, en, _) in extensions.commands().items() if c not in own]


def api(method: str, params: dict | None = None, timeout: int = 70) -> dict:
    token = os.environ["TELEGRAM_BOT_TOKEN"]
    data = urllib.parse.urlencode(params or {}).encode()
    req = urllib.request.Request(f"https://api.telegram.org/bot{token}/{method}", data=data)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode())


def load():
    cfg = monitor.load_config(CONFIG)  # also sets the message language
    tz = ZoneInfo(cfg["timezone"])
    return cfg, tz, monitor.State(DATABASE)


def cmd_today(cfg, tz, state):
    return digest.briefing("daily", state, tz, monitor.esc, None, None, cfg["moodle"].get("grade_weights") or {}, cfg["codes"],
                           extensions.briefing("daily", cfg, state, tz, monitor.esc))


def cmd_week(cfg, tz, state):
    text = digest.briefing("weekly", state, tz, monitor.esc, None, None, cfg["moodle"].get("grade_weights") or {}, cfg["codes"],
                           extensions.briefing("weekly", cfg, state, tz, monitor.esc))
    return text.replace("下周概览", "未来 7 天", 1).replace("Next week", "The next 7 days", 1)


def cmd_due(cfg, tz, state):
    now = datetime.now(tz)
    open_flag = state.flag("moodle:due_open")
    items = [d for d in digest.deadlines(state, tz) if now - timedelta(days=1) <= d["when"] <= now + timedelta(days=14)]
    text = digest.task_block(items, now, monitor.esc, tr("⏰ <b>未来两周的截止</b>", "⏰ <b>Due in the next two weeks</b>"),
                             tr("近期没有截止 ✨", "Nothing due soon ✨"), limit=15)
    note = "" if open_flag else tr("\n<i>（完成状态要等下一次检查后才准确）</i>", "\n<i>(done / not done is accurate after the next check)</i>")
    return text + note


def cmd_code(cfg, tz, state):
    import codes
    return codes.summary(state, tz, cfg["codes"], monitor.esc)


def cmd_grades(cfg, tz, state):
    return digest.grade_block(state, cfg["moodle"].get("grade_weights") or {}, monitor.esc) or tr("🎓 还没有出分的项目", "🎓 Nothing graded yet")


def cmd_ontrack(cfg, tz, state):
    import ontrack
    return ontrack.summary(state, monitor.esc, datetime.now(tz).date())


def cmd_exams(cfg, tz, state):
    import portal
    return portal.summary(state, tz, monitor.esc)


def cmd_status(cfg, tz, state):
    login = health.login_line(health.login_status(monitor.run_json), monitor.esc)
    server = "\n".join(f"{'✅' if ok else '⚠️'} {monitor.esc(text)}" for _, text, ok in health.server_status(cfg["health"]))
    last = state.db.execute("SELECT MAX(at) FROM flags").fetchone()[0]
    return f"{login}\n\n" + tr("🖥 <b>服务器</b>\n", "🖥 <b>Server</b>\n") + server + (
        tr("\n\n<i>最近一次检查：", "\n\n<i>Last check: ") + f"{datetime.fromtimestamp(last, tz):%m/%d %H:%M}</i>" if last else "")


def fmt_hours(hours: list[int]) -> str:
    return tr("、", ", ").join((tr(f"{h // 24} 天", f"{h // 24} day{'s' if h != 24 else ''}") if h % 24 == 0
                                else tr(f"{h} 小时", f"{h} h")) for h in hours)


def cmd_remind(cfg, tz, state, args=()):
    args = [a for a in args if a]
    if args and args[0].lower() in ("reset", "默认", "重置"):
        monitor.save_reminders(state, None)
        hours = fmt_hours(monitor.reminder_hours(state, cfg))
        return tr(f"⏰ 已恢复默认：截止前 {hours} 提醒", f"⏰ Back to the default: reminders {hours} before a deadline")
    if args:
        try:
            hours = monitor.parse_remind(args)
        except ValueError as exc:
            return f"⚠️ {monitor.esc(exc)}"
        monitor.save_reminders(state, hours)
        return tr(f"⏰ 好的，以后在截止前 <b>{fmt_hours(hours)}</b> 提醒（Moodle 作业和 OnTrack 任务）。\n"
                  "<i>已提交的作业不会再提醒；恢复默认发 /remind reset</i>",
                  f"⏰ OK: reminders <b>{fmt_hours(hours)}</b> before each deadline (Moodle tasks and OnTrack).\n"
                  "<i>Submitted work is never reminded; send /remind reset for the default</i>")
    now = fmt_hours(monitor.reminder_hours(state, cfg))
    return tr(f"⏰ 现在会在截止前 <b>{now}</b> 提醒。\n"
              "改成别的：<code>/remind 7 3 1</code>（天）或 <code>/remind 2 12h</code>（12h = 12 小时），最多 5 个；"
              "恢复默认：<code>/remind reset</code>",
              f"⏰ Reminders now come <b>{now}</b> before a deadline.\n"
              "Change: <code>/remind 7 3 1</code> (days) or <code>/remind 2 12h</code> (12h = 12 hours), up to 5; "
              "default: <code>/remind reset</code>")


def okta_howto() -> str:
    return tr("🔐 <b>更新 Okta 登录</b>（服务器用它自动续 OnTrack 登录）\n"
              "1. 电脑 Chrome 打开 <code>monashuni.okta.com</code> 并登录\n"
              "2. 按 Cmd+Option+I → Network → 刷新页面 → 点第一条请求\n"
              "3. 在 Request Headers 里复制整个 <code>cookie</code> 的值\n"
              "4. 发给我：<code>/okta 粘贴的内容</code>\n"
              "<i>我收到后会立刻删掉那条消息。登录后别点退出，否则服务器这份也会失效。"
              "Okta 会话到期本身不影响已续好的 OnTrack 登录。</i>",
              "🔐 <b>Update the Okta login</b> (the server uses it to renew OnTrack)\n"
              "1. Sign in at <code>monashuni.okta.com</code> in Chrome on your computer\n"
              "2. Cmd+Option+I (Ctrl+Shift+I) → Network → reload → click the first request\n"
              "3. Under Request Headers, copy the whole <code>cookie</code> value\n"
              "4. Send it here: <code>/okta pasted-value</code>\n"
              "<i>I delete that message straight away. Don't sign out afterwards, or the server's copy dies too. "
              "The Okta session expiring later doesn't affect an OnTrack login that was already renewed.</i>")


def okta_cookie_from(text: str) -> str:
    """The cookie header pasted after /okta, tolerating quotes, a 'cookie:' label and line breaks."""
    parts = text.split(None, 1)
    raw = parts[1] if len(parts) > 1 else ""
    raw = re.sub(r"\s*\n\s*", " ", raw).strip().strip("'\"")
    if raw.lower().startswith("cookie:"):
        raw = raw[7:].strip()
    return raw


def cmd_okta(cfg, tz, cookie: str) -> str:
    import ontrack
    if cookie.count("=") < 2 or len(cookie) < 40:
        return okta_howto()
    info = ontrack.okta_session(cookie)
    if not info:
        return tr("⚠️ 这份 Okta 登录无效或已经退出，服务器上原来的没有改动。\n"
                  "请确认是在<b>已登录</b>的 monashuni.okta.com 页面复制的整段 cookie。",
                  "⚠️ That Okta login is invalid or signed out; nothing on the server was changed.\n"
                  "Copy the whole cookie from a <b>signed-in</b> monashuni.okta.com page.")
    target = ontrack.OKTA_COOKIE
    if target.exists():
        shutil.copy2(target, target.with_name("okta.cookie.prev"))
    ontrack._write_secret(target, cookie + "\n")
    try:
        until = datetime.fromisoformat(str(info.get("expiresAt")).replace("Z", "+00:00")).astimezone(tz)
        lines = [tr(f"✅ Okta 登录已更新（这份 Okta 会话到 {until:%m/%d %H:%M} 过期）",
                    f"✅ Okta login updated (this session expires {until:%m/%d %H:%M})")]
    except ValueError:
        lines = [tr("✅ Okta 登录已更新", "✅ Okta login updated")]
    try:
        ontrack.renew_from_okta()
        ontrack.access_token(force=True)
        ontrack.api_get("projects")
        exp = ontrack.refresh_expiry()
        lines.append(tr("✓ OnTrack 已续期", "✓ OnTrack renewed")
                     + (tr(f"，标注有效到 {exp.astimezone(tz):%m/%d}", f", valid until {exp.astimezone(tz):%m/%d}") if exp else ""))
    except Exception as exc:
        lines.append(tr("⚠️ OnTrack 续期失败：", "⚠️ OnTrack renewal failed: ") + monitor.esc(str(exc)[:120]))
    lines += extensions.okta_renewed()
    return "\n".join(lines)


HELP_GROUPS = [(("📅 日程", "📅 Schedule"), ["today", "week", "due", "code"]),
               (("🎓 学业", "🎓 Study"), ["grades", "exams", "ontrack", "remind"]),
               (("⚙️ 系统", "⚙️ System"), ["status", "okta", "help"])]


def cmd_help(cfg, tz, state):
    desc = dict(commands())
    out = [tr("🤖 <b>指令</b>", "🤖 <b>Commands</b>")]
    shown = {n for _, names in HELP_GROUPS for n in names}
    more = [n for n in desc if n not in shown]
    for title, names in HELP_GROUPS + ([(("🧩 扩展", "🧩 Extensions"), more)] if more else []):
        out.append(f"\n<b>{tr(*title)}</b>")
        out += [f"/{n} — {desc[n]}" for n in names if n in desc]
    return "\n".join(out)


HANDLERS = {"today": cmd_today, "week": cmd_week, "due": cmd_due, "code": cmd_code, "grades": cmd_grades,
            "ontrack": cmd_ontrack, "remind": cmd_remind, "exams": cmd_exams, "status": cmd_status,
            "help": cmd_help, "start": cmd_help}


split_message = monitor.split_message  # shared with the monitor's pushes


def is_owner(msg: dict) -> bool:
    chat = msg.get("chat") or {}
    sender = msg.get("from") or {}
    return (str(chat.get("id")) == os.environ.get("TELEGRAM_CHAT_ID")
            and chat.get("type") == "private"
            and str(sender.get("id")) == os.environ.get("TELEGRAM_CHAT_ID")  # private chat id == user id
            and (not monitor.ALLOWED_TELEGRAM_USERNAME
                 or str(sender.get("username") or "").lower() == monitor.ALLOWED_TELEGRAM_USERNAME))


def main() -> int:
    monitor.verify_recipient()  # refuse to run against anyone but the owner chat
    monitor.load_config(CONFIG)  # message language for the command menu
    api("setMyCommands", {"commands": json.dumps([{"command": c, "description": d} for c, d in commands()])})
    # drop anything that queued up while the bot was offline
    pending = api("getUpdates", {"offset": -1, "timeout": 0}).get("result") or []
    offset = pending[-1]["update_id"] + 1 if pending else None
    print("bot started", flush=True)
    while True:
        try:
            res = api("getUpdates", {"timeout": 50, "allowed_updates": json.dumps(["message"]),
                                     **({"offset": offset} if offset else {})})
        except Exception as exc:
            print(f"poll error: {monitor.err_name(exc)}", file=sys.stderr, flush=True)
            time.sleep(10)
            continue
        for upd in res.get("result") or []:
            offset = upd["update_id"] + 1
            msg = upd.get("message") or {}
            text = str(msg.get("text") or "").strip()
            if not text.startswith("/") or not is_owner(msg):
                continue  # silently ignore everyone else and non-commands
            parts = text[1:].split()
            if not parts:
                continue  # just "/"
            name, args = parts[0].split("@")[0].lower(), parts[1:]
            if name == "okta":
                cookie = okta_cookie_from(text)
                if cookie:  # a login secret: take it out of the chat history right away
                    try:
                        api("deleteMessage", {"chat_id": msg["chat"]["id"], "message_id": msg["message_id"]})
                        deleted = True
                    except Exception:
                        deleted = False
                try:
                    cfg, tz, state = load()
                    state.db.close()
                    reply = cmd_okta(cfg, tz, cookie)
                except Exception as exc:
                    print(f"okta error: {type(exc).__name__}", file=sys.stderr, flush=True)
                    reply = tr("⚠️ 更新 Okta 登录时出错：", "⚠️ Updating the Okta login failed: ") + f"<code>{monitor.esc(type(exc).__name__)}</code>"
                if cookie and not deleted:
                    reply += tr("\n⚠️ 没能自动删除你发的那条消息，请手动删掉", "\n⚠️ Couldn't delete your message: please delete it yourself")
                try:
                    monitor.telegram_send(reply)
                except Exception as exc:
                    print(f"reply error: {type(exc).__name__}", file=sys.stderr, flush=True)
                continue
            handler = HANDLERS.get(name) or (extensions.commands().get(name) or (None,))[-1]
            if not handler:
                try:
                    monitor.telegram_send(tr("不认识这个指令，发 /help 看看可用的指令。", "Unknown command. Send /help for the list."))
                except Exception as exc:
                    print(f"reply error: {type(exc).__name__}", file=sys.stderr, flush=True)
                continue
            try:
                cfg, tz, state = load()
                reply = handler(cfg, tz, state, args) if handler is cmd_remind else handler(cfg, tz, state)
                state.db.close()
            except Exception as exc:
                traceback.print_exc()
                reply = tr(f"⚠️ 执行 /{name} 时出错：", f"⚠️ /{name} failed: ") + f"<code>{monitor.esc(str(exc)[:200])}</code>"
            try:
                for part in split_message(reply):
                    monitor.telegram_send(part)
            except Exception as exc:
                print(f"reply error: {exc}", file=sys.stderr, flush=True)


if __name__ == "__main__":
    raise SystemExit(main())
