"""Daily / weekly briefing and the iCalendar feed.

Both read what the regular monitor run already stores (Moodle deadlines and
submission status, Ed lesson due dates, OnTrack target dates, exams, grades) and
refresh the live bits they need, so a briefing still works when one source is
temporarily unavailable.
"""

from __future__ import annotations

import hashlib
import html
import json
import os
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from i18n import t as tr, weekday


# ---------------------------------------------------------------- shared data

def _rows(state, source: str) -> list[dict]:
    return [json.loads(r[0]) for r in
            state.db.execute("SELECT data FROM items WHERE source=?", (source,)).fetchall()]


def _rows_like(state, prefix: str) -> list[tuple[str, dict]]:
    return [(r[0], json.loads(r[1])) for r in
            state.db.execute("SELECT source, data FROM items WHERE source LIKE ?", (prefix + "%",)).fetchall()]


def deadlines(state, tz) -> list[dict]:
    """Moodle due items + Ed lessons with a due date, as {when, unit, title, kind, url}."""
    out = []
    flag = state.flag("moodle:due_open")
    open_ids = set(json.loads(flag[0])) if flag else None  # Moodle stops listing finished tasks
    subs = {r[0]: json.loads(r[1]) for r in state.db.execute(
        "SELECT key, data FROM items WHERE source='moodle:subs'").fetchall()}  # real submission status
    for d in _rows(state, "moodle:due"):
        epoch = d.get("due_at")
        if not epoch:
            continue
        unit = str(d.get("unit_code") or "").split()[0] if d.get("unit_code") else ""
        url = d.get("url")
        if not url and d.get("type") and d.get("activity_id"):
            url = f"{_moodle_base(state)}/mod/{d['type']}/view.php?id={d['activity_id']}"
        sub = subs.get(str(d.get("id")))
        done = open_ids is not None and str(d.get("id")) not in open_ids
        if sub and sub.get("done"):
            done = True
        out.append({"when": datetime.fromtimestamp(int(epoch), tz), "unit": unit, "title": d.get("name") or tr("任务", "Task"),
                    "kind": d.get("type") or "moodle", "url": url, "uid": f"moodle-{d.get('id')}",
                    "done": done, "note": None if done or not sub else sub.get("status") or None})
    unit_codes = {k.split(":")[-1]: v for k, v in _unit_codes(state).items()}
    for source, l in _rows_like(state, "ed:lessons:"):
        if not l.get("dueAt"):
            continue
        course = source.split(":")[-1]
        try:
            when = datetime.fromisoformat(str(l["dueAt"]).replace("Z", "+00:00")).astimezone(tz)
        except ValueError:
            continue
        out.append({"when": when, "unit": unit_codes.get(course, "Ed"), "title": l.get("title") or "Lesson",
                    "kind": "ed lesson", "url": f"https://edstem.org/{_ed_region(state)}/courses/{course}/lessons/{l.get('id')}",
                    "uid": f"ed-lesson-{l.get('id')}", "done": l.get("status") == "completed"})
    # Moodle can list the same activity twice (e.g. assignment + calendar event): keep one
    seen, unique = set(), []
    for d in out:
        key = (d["unit"], str(d["title"]).strip().lower(), d["when"].strftime("%Y%m%d%H%M"))
        if key in seen:
            if d.get("done") is False:
                for u in unique:  # an open twin wins over a done one
                    if (u["unit"], str(u["title"]).strip().lower(), u["when"].strftime("%Y%m%d%H%M")) == key:
                        u["done"] = False
            continue
        seen.add(key)
        unique.append(d)
    out = unique
    for r in _rows(state, "ontrack:tasks"):
        if not r.get("relevant") or not r.get("target"):
            continue
        try:
            when = datetime.fromisoformat(str(r["target"])[:10] + "T23:59").replace(tzinfo=tz)
        except ValueError:
            continue
        out.append({"when": when, "unit": r.get("unit") or "OnTrack", "title": f"{r.get('abbr')} {r.get('name')}" + tr("（OnTrack 目标日）", " (OnTrack target date)"),
                    "kind": "ontrack", "url": r.get("url"), "uid": f"ontrack-{r.get('project')}-{r.get('def')}",
                    "done": r.get("status") not in ("not_started", "working_on_it", "need_help", "redo",
                                                    "fix_and_resubmit", "attention_required")})
    return sorted(out, key=lambda x: x["when"])


def _moodle_base(state) -> str:
    row = state.flag("moodle:base_url")  # set by every monitor run from config moodle.base_url
    return (row[0] if row else "https://learning.monash.edu").rstrip("/")


def _ed_region(state) -> str:
    row = state.flag("ed:region")  # set by every monitor run from config ed.region
    return row[0] if row else "au"


def _unit_codes(state) -> dict[str, str]:
    row = state.flag("ed:unit_codes")
    return json.loads(row[0]) if row else {}


# ---------------------------------------------------------------- lessons / grades

def unfinished_lessons(state, tz) -> list[dict]:
    """Ed lessons that are open now but not completed, oldest first."""
    now = datetime.now(tz)
    codes = _unit_codes(state)
    out = []
    for source, l in _rows_like(state, "ed:lessons:"):
        if l.get("status") in (None, "completed"):
            continue  # None = stored before status tracking; skip until refreshed
        opened = None
        if l.get("availableAt"):
            try:
                opened = datetime.fromisoformat(str(l["availableAt"]).replace("Z", "+00:00")).astimezone(tz)
            except ValueError:
                opened = None
        if opened and opened > now:
            continue
        course = source.split(":")[-1]
        out.append({"unit": codes.get(course, "Ed"), "title": str(l.get("title") or "Lesson").strip(),
                    "module": l.get("moduleName"), "opened": opened, "status": l.get("status"),
                    "url": f"https://edstem.org/{_ed_region(state)}/courses/{course}/lessons/{l.get('id')}",
                    "behind": bool(opened and now - opened > timedelta(days=7))})
    return sorted(out, key=lambda x: (x["unit"], x["opened"] or now))


def _pct(grade: Any, rng: Any) -> float | None:
    try:
        value = float(str(grade).replace("%", "").strip())
    except ValueError:
        return None
    m = re.match(r"\s*([\d.]+)\s*[-–]\s*([\d.]+)", str(rng or ""))
    if m and float(m.group(2)) > float(m.group(1)):
        lo, hi = float(m.group(1)), float(m.group(2))
        return (value - lo) / (hi - lo) * 100
    return value if "%" in str(grade) or rng is None else None


def num(x: float) -> str:
    """12.0 → '12', 0.5 → '0.5', 0.45 → '0.45', 43.2 → '43.2' (small weights must not round to 0)."""
    text = f"{x:.2f}" if abs(x) < 10 else f"{x:.1f}"
    return text.rstrip("0").rstrip(".") if "." in text else text


def counts_for_wam(unit: str) -> bool:
    """MPU units (Malaysian general studies, pass/fail) are not part of the WAM estimate."""
    return not str(unit).upper().startswith("MPU")


def _graded(state) -> dict[str, list[tuple[str, float]]]:
    out: dict[str, list[tuple[str, float]]] = {}
    for g in _rows(state, "moodle:grades"):
        pct = _pct(g.get("grade"), g.get("range"))
        if pct is not None and g.get("unit") and str(g["unit"]) != "None":
            out.setdefault(str(g["unit"]), []).append((str(g.get("name") or "").strip().lower(), pct))
    return out


def _label(name: str) -> str:
    """'Assignment 1: Sets … (10%)' / 'Assigment 1 Part 3: Q&A (4%)' → 'assignment1' / 'assigment1' (+ part)."""
    head = re.split(r"[:(]", name, 1)[0]
    return re.sub(r"[^a-z0-9]", "", head.lower())


def _drop_parent_totals(named: dict[str, float]) -> dict[str, float]:
    """Moodle often lists an assessment's total next to its parts ("Assignment 1 (10%)" and
    "Assignment 1 Part 1 (0.5%)" … "Part 3 (4%)"): keep the parts, drop a total they add up to."""
    from difflib import SequenceMatcher
    out = dict(named)
    for name, w in named.items():
        if "part" in name:
            continue
        base = _label(name)
        parts = [pw for pn, pw in named.items() if pn != name and "part" in pn
                 and SequenceMatcher(None, _label(pn).split("part")[0], base).ratio() >= 0.9]
        if parts and abs(sum(parts) - w) < 0.01:
            out.pop(name, None)
    return out


def _weight_groups(state, weights: dict, unit: str, auto: dict | None = None) -> dict[str, tuple[float, str]]:
    """{name or fragment: (weight %, "exact" | "part")} — Moodle "(Weight: x%)" names, then config fragments."""
    auto = _weighted_names(state) if auto is None else auto
    groups = {k: (v, "exact") for k, v in _drop_parent_totals(auto.get(unit, {})).items()}
    groups.update({str(k).strip().lower(): (float(v), "part") for k, v in (weights.get(unit) or {}).items()})
    return groups


def _activity_names(state) -> dict[str, set[str]]:
    """{unit: lower-case names of every Moodle activity} — to know how many quizzes a group has in all."""
    ids = json.loads((state.flag("moodle:unit_ids") or ("{}",))[0])
    out: dict[str, set[str]] = {}
    for source, a in _rows_like(state, "moodle:materials:"):
        unit = ids.get(source.split(":")[-1])
        if unit and a.get("name"):
            out.setdefault(unit, set()).add(str(a["name"]).strip().lower())
    return out


def _matched(groups: dict, items: list[tuple[str, float]],
             activities: set[str] | None = None) -> dict[str, tuple[float, float]]:
    """{group: (weight earned so far, mean % of its graded items)}; each graded item counts once.

    A name-fragment group ("pre-reading quiz": 10) covers many activities; while only some are
    graded it carries the matching share of its weight (5 of 12 quizzes → 10% × 5/12), so the
    mark so far and the pass outlook don't treat the whole 10% as already decided.
    """
    out, used = {}, set()
    for how in ("exact", "part"):  # exact Moodle names first, so a config fragment can't count them again
        for key, (w, kind) in groups.items():
            if kind != how:
                continue
            pcts = [p for i, (n, p) in enumerate(items) if i not in used and (n == key if how == "exact" else key in n)]
            if pcts:
                used |= {i for i, (n, _) in enumerate(items) if (n == key if how == "exact" else key in n)}
                share = w
                if how == "part":
                    total = len({n for n in (activities or set()) if key in n} | {n for n, _ in items if key in n})
                    share = w * min(1.0, len(pcts) / total) if total else w
                out[key] = (share, sum(pcts) / len(pcts))
    return out


def grade_summary(state, weights: dict) -> tuple[list[dict], float | None]:
    """Per-unit current mark from graded Moodle items, and a first-year WAM estimate.

    Weights come from "(Weight: 12%)" in Moodle activity / grade-item names plus config
    `grade_weights` ({"ABC1003": {"pre-reading quiz": 10}}: a name fragment shared by a group).
    When a unit has weighted items, only those count: practice quizzes, completion-style
    completion ticks and other unweighted items are left out, and a unit whose weighted items
    are not graded yet has no mark (mark None). Only a unit without any weight information falls
    back to the plain average of what is graded. MPU units are not in the WAM estimate.
    """
    auto = _weighted_names(state)
    acts = _activity_names(state)
    units = []
    for unit, items in sorted(_graded(state).items()):
        groups = _weight_groups(state, weights, unit, auto)
        if groups:
            matched = _matched(groups, items, acts.get(unit))
            covered = sum(w for w, _ in matched.values())
            if covered > 0:
                mark = sum(w * m for w, m in matched.values()) / covered
                units.append({"unit": unit, "mark": mark, "items": len(items), "weighted": True, "covered": covered,
                              "basis": tr(f"按占比加权，已出分的计分项目占总分 {num(covered)}%",
                                          f"weighted; graded items cover {num(covered)}% of the unit")})
            else:
                units.append({"unit": unit, "mark": None, "items": len(items), "weighted": True, "covered": 0.0,
                              "basis": tr(f"计分项目还没出分；已出分的 {len(items)} 项没标占比（多为练习或完成度），不计入",
                                          f"no weighted item graded yet; the {len(items)} graded items have no weight "
                                          "(mostly practice or completion) and don't count")})
            continue
        mark = sum(p for _, p in items) / len(items)
        units.append({"unit": unit, "mark": mark, "items": len(items), "weighted": False, "covered": None,
                      "basis": tr(f"Moodle 没标占比，{len(items)} 项已出分的简单平均",
                                  f"no weights on Moodle; plain average of {len(items)} graded items")})
    # Monash WAM: credit points x year weighting (first-year units 0.5); all units here are 6cp level-1,
    # so the estimate is the plain mean of the unit marks.
    marks = [u["mark"] for u in units if u["mark"] is not None and counts_for_wam(u["unit"])]
    wam = sum(marks) / len(marks) if marks else None
    return units, wam


def grade_block(state, weights: dict, esc: Callable) -> str | None:
    """One block per unit: current mark, then how far to a pass; workings folded away."""
    units, wam = grade_summary(state, weights)
    outlook = {o["unit"]: o for o in pass_outlook(state, weights)}
    names = sorted({u["unit"] for u in units} | set(outlook))
    if not names:
        return None
    by = {u["unit"]: u for u in units}
    head = tr("🎓 <b>成绩</b>", "🎓 <b>Grades</b>") + (tr(" · WAM 估算 ", " · WAM estimate ") + f"<b>{wam:.1f}</b>" if wam is not None else "")
    out = [head, tr("<i>只算已出分的计分项目；MPU 课不计入 WAM，仅供参考</i>",
                    "<i>Only graded, weighted items count; MPU units are left out of the WAM. An estimate only.</i>")]
    detail = []
    for unit in names:
        u, o = by.get(unit), outlook.get(unit)
        mark = f"<b>{u['mark']:.1f}%</b>" if u and u["mark"] is not None else "—"
        out.append(f"\n<b>{esc(unit)}</b>  {mark}")
        if u and u["mark"] is not None and u.get("covered") is not None:
            sub = tr(f"已出分 {num(u['covered'])}%", f"{num(u['covered'])}% graded")
        elif u and u["mark"] is not None:
            sub = tr("Moodle 没标占比，按已出分项简单平均", "no weights on Moodle: plain average of graded items")
        else:
            sub = tr("计分项目还没出分", "nothing weighted graded yet")
        if o and o["outcome"] == "passed":
            sub += tr(" · ✅ 已过及格线", " · ✅ passed")
        elif o and o["outcome"] == "unreachable":
            sub += tr(" · ❌ 剩余全拿满也不到 50", " · ❌ can't reach 50 even with full marks")
        elif o and o["outcome"] in ("on-track", "at-risk"):
            icon = "🟠" if o["outcome"] == "at-risk" else "🟢"
            sub += tr(f" · {icon} 及格需剩余平均 <b>{o['need_avg']:.0f}%</b>", f" · {icon} need <b>{o['need_avg']:.0f}%</b> on the rest to pass")
        out.append(f"└ {sub}")
        if o and o["graded_weight"]:
            line = f"<b>{esc(unit)}</b> " + tr(f"已拿 {num(o['earned'])} / {num(o['graded_weight'])} 分，"
                                               f"及格还差 {o['needed']:.1f} 分（剩余 {num(o['pending'])}%）",
                                               f"{num(o['earned'])} / {num(o['graded_weight'])} marks so far, "
                                               f"{o['needed']:.1f} more to pass ({num(o['pending'])}% to go)")
        else:
            line = f"<b>{esc(unit)}</b> " + (esc(u["basis"]) if u else tr("还没有出分", "nothing graded yet"))
        if o and o["unlisted"] >= 1:
            line += tr(f"；{num(o['unlisted'])}% 在 Moodle 没标占比（多为期末考试）",
                       f"; {num(o['unlisted'])}% has no weight on Moodle (usually the final exam)")
        detail.append(line)
    out.append("")
    out.append(fold(detail + [tr("按 Moodle 标注的占比估算，未计 hurdle（如期末最低分要求）",
                                 "Estimated from the weights on Moodle; hurdles (e.g. a minimum exam mark) are not modelled")],
                    tr("📐 计算明细（点开）", "📐 Workings (tap to open)")))
    return "\n".join(out)


def fmt_unit_mark(u: dict, esc: Callable) -> str:
    mark = "—" if u["mark"] is None else f"{u['mark']:.1f}%"
    return f"• <b>{esc(u['unit'])}</b> {mark}（{esc(u['basis'])}）"


def fmt_wam(wam: float | None) -> str:
    if wam is None:
        return tr("WAM 估算：暂无（计分项目还没出分）", "WAM estimate: none yet (nothing weighted is graded)")
    return tr(f"WAM 估算：<b>{wam:.1f}</b>（只算已出分的计分项目，MPU 不计，仅供参考）",
              f"WAM estimate: <b>{wam:.1f}</b> (graded weighted items only, MPU left out; an estimate)")


WEIGHT_RE = re.compile(r"weight\w*\s*[:：]?\s*(\d+(?:\.\d+)?)\s*%|\((\d+(?:\.\d+)?)\s*%\)\s*$", re.I)


def weight_in(name: str) -> float | None:
    """'Assessment 1 (Weight: 12%)' / 'Assignment 1: Sets (10%)' → 12.0 / 10.0."""
    m = WEIGHT_RE.search(str(name or "").strip())
    return float(m.group(1) or m.group(2)) if m else None
PASS_MARK = 50.0


def _weighted_names(state) -> dict[str, dict[str, float]]:
    """{unit: {item name (lower): weight %}} from Moodle activity and grade-item names."""
    ids = json.loads((state.flag("moodle:unit_ids") or ("{}",))[0])
    out: dict[str, dict[str, float]] = {}
    for source, a in _rows_like(state, "moodle:materials:"):
        unit = ids.get(source.split(":")[-1])
        w = weight_in(a.get("name"))
        if unit and w is not None:
            out.setdefault(unit, {})[str(a["name"]).strip().lower()] = w
    for g in _rows(state, "moodle:grades"):
        w = weight_in(g.get("name"))
        if g.get("unit") and w is not None:
            out.setdefault(str(g["unit"]), {})[str(g["name"]).strip().lower()] = w
    return out


def pass_outlook(state, weights: dict) -> list[dict]:
    """Per unit: marks earned so far (out of 100), weight already graded, and what the rest needs for 50%.

    Weights come from "(Weight: 12%)" in Moodle names, plus config `grade_weights`
    ({"ABC1003": {"pre-reading quiz": 10}} — a name fragment shared by a group of items).
    Hurdles (e.g. a minimum exam mark) are not modelled.
    """
    graded = _graded(state)
    auto = _weighted_names(state)
    acts = _activity_names(state)
    out = []
    for unit in sorted(set(auto) | {u for u in weights if u in graded or u in auto}):
        groups = _weight_groups(state, weights, unit, auto)
        if not groups:
            continue
        matched = _matched(groups, graded.get(unit, []), acts.get(unit))
        earned = sum(w * m / 100 for w, m in matched.values())
        done_w = sum(w for w, _ in matched.values())
        listed = sum(w for w, _ in groups.values())
        pending = max(0.0, 100 - done_w)
        needed = max(0.0, PASS_MARK - earned)
        need_avg = needed / pending * 100 if pending > 0 else None
        if earned >= PASS_MARK:
            outcome = "passed"
        elif need_avg is None or need_avg > 100:
            outcome = "unreachable"
        elif done_w == 0:
            outcome = "not-started"
        else:
            outcome = "at-risk" if need_avg > 70 else "on-track"
        out.append({"unit": unit, "earned": earned, "graded_weight": done_w, "pending": pending,
                    "needed": needed, "need_avg": need_avg, "outcome": outcome,
                    "unlisted": max(0.0, 100 - listed)})
    return out


def fmt_outlook(o: dict, esc: Callable) -> str:
    head = f"📊 <b>{esc(o['unit'])}</b> "
    if o["outcome"] == "not-started":
        body = tr(f"还没有带占比的项目出分（{num(o['pending'])}% 待考核）", f"nothing weighted graded yet ({num(o['pending'])}% to go)")
    else:
        rate = o["earned"] / o["graded_weight"] * 100 if o["graded_weight"] else 0
        body = tr(f"已拿 <b>{num(o['earned'])}</b> / {num(o['graded_weight'])} 分（得分率 {rate:.0f}%）",
                  f"<b>{num(o['earned'])}</b> / {num(o['graded_weight'])} marks so far ({rate:.0f}%)")
        if o["outcome"] == "passed":
            body += tr(" · ✅ 已过 50 分及格线", " · ✅ past the 50 pass mark")
        elif o["outcome"] == "unreachable":
            body += tr(f" · ❌ 剩余 {num(o['pending'])}% 全拿满也不到 50", f" · ❌ full marks on the last {num(o['pending'])}% still won't reach 50")
        else:
            icon = "🟠" if o["outcome"] == "at-risk" else "🟢"
            body += tr(f"\n   {icon} 及格还差 {o['needed']:.1f} 分：剩余 {num(o['pending'])}% 平均需拿 <b>{o['need_avg']:.0f}%</b>",
                       f"\n   {icon} {o['needed']:.1f} more to pass: average <b>{o['need_avg']:.0f}%</b> on the last {num(o['pending'])}%")
    if o["unlisted"] >= 1:
        body += tr(f"\n   <i>其中 {o['unlisted']:.0f}% 在 Moodle 没标占比（多为期末考试），按未出分计</i>",
                   f"\n   <i>{o['unlisted']:.0f}% has no weight on Moodle (usually the final exam) and counts as not graded yet</i>")
    return head + body


def fmt_left(delta: timedelta) -> str:
    secs = int(delta.total_seconds())
    if secs < 0:
        return tr("已逾期", "overdue")
    d, h = secs // 86400, secs % 86400 // 3600
    if d:
        return tr(f"剩 {d} 天 {h} 小时", f"{d} d {h} h left") if h else tr(f"剩 {d} 天", f"{d} d left")
    return tr(f"剩 {h} 小时", f"{h} h left") if h else tr(f"剩 {max(secs // 60, 1)} 分钟", f"{max(secs // 60, 1)} min left")


def fold(lines: list[str], title: str) -> str:
    """Secondary detail in a Telegram expandable quote: one line shows, a tap opens the rest."""
    return f"<blockquote expandable>{title}\n" + "\n".join(lines) + "</blockquote>"


def day_label(d: date, today: date) -> str:
    """'周一 11/30 · 剩 4 天' / '今天' / '明天' / '已逾期' — one countdown per day instead of per line."""
    diff = (d - today).days
    rel = (tr("今天", "today") if diff == 0 else tr("明天", "tomorrow") if diff == 1 else
           tr("后天", "in 2 days") if diff == 2 else tr("已逾期", "overdue") if diff < 0 else tr(f"剩 {diff} 天", f"in {diff} days"))
    return f"{weekday(d.weekday())} {d.month}/{d.day} · {rel}"


def task_block(items: list[dict], now: datetime, esc: Callable, title: str, empty: str, limit: int = 20) -> str:
    """Deadlines grouped by day (one heading with the countdown, then 'time · unit · title' lines);
    finished ones folded into a tap-to-open quote."""
    if not items:
        return f"{title}\n{empty}"
    todo = sorted((d for d in items if not d.get("done")), key=lambda d: d["when"])
    done = sorted((d for d in items if d.get("done")), key=lambda d: d["when"])

    def name(d):
        t = esc(html.unescape(str(d["title"])))  # Moodle names arrive HTML-escaped ("Q&amp;A")
        return f'<a href="{esc(d["url"])}">{t}</a>' if d.get("url") else t

    out = [title + (tr(f" · <b>未完成 {len(todo)}</b>", f" · <b>{len(todo)} open</b>") if todo else "")]
    if not todo:
        out.append(tr("未完成：没有 ✨", "Open: none ✨"))
    last = None
    for d in todo[:limit]:
        day = d["when"].date()
        if day != last:
            out.append(f"\n<b>{day_label(day, now.date())}</b>")
            last = day
        left = d["when"] - now
        icon = "❗" if left.total_seconds() < 0 else "🔴" if left < timedelta(hours=24) else "🟠" if left < timedelta(hours=72) else "🟢"
        out.append(f"{icon} <code>{d['when']:%H:%M}</code> <b>{esc(d['unit'])}</b> {name(d)}"
                   + (f"\n      ⚠️ {esc(d['note'])}" if d.get("note") else ""))
    if len(todo) > limit:
        out.append(tr(f"… 还有 {len(todo) - limit} 项", f"… and {len(todo) - limit} more"))
    if done:
        out.append("")
        # finished items need no link: plain titles keep the message under Telegram's one-message size
        out.append(fold([f"☑️ {d['when']:%m/%d} <b>{esc(d['unit'])}</b> {esc(html.unescape(str(d['title'])))}"
                         for d in done[:limit]]
                        + ([tr(f"… 还有 {len(done) - limit} 项", f"… and {len(done) - limit} more")] if len(done) > limit else []),
                        tr(f"✅ <b>已完成 {len(done)} 项</b>（点开查看）", f"✅ <b>{len(done)} done</b> (tap to open)")))
    return "\n".join(out)

# ---------------------------------------------------------------- briefing

def briefing(kind: str, state, tz, esc: Callable, live_due: list[dict] | None = None,
             notes: list[str] | None = None, weights: dict | None = None, codes_cfg: dict | None = None,
             extra: list[str] | None = None) -> str:
    now = datetime.now(tz)
    today = now.date()
    days = 1 if kind == "daily" else 7
    start = today if kind == "daily" else today + timedelta(days=1)
    end = start + timedelta(days=days)
    last = end - timedelta(days=1)
    title = (tr(f"☀️ <b>早报 · {today.month}月{today.day}日 {weekday(today.weekday())}</b>",
                f"☀️ <b>Morning briefing · {weekday(today.weekday())} {today.day}/{today.month}</b>") if kind == "daily"
             else tr(f"🗓 <b>下周概览 · {start.month}/{start.day} – {last.month}/{last.day}</b>",
                     f"🗓 <b>Next week · {start.day}/{start.month} – {last.day}/{last.month}</b>"))
    parts = [title, *(extra or [])]  # extra: blocks from extensions

    # attendance codes posted for classes in this window (reminder only, never submitted)
    if codes_cfg and codes_cfg.get("enabled", True):
        try:
            import codes as codes_mod
            ahead = 0 if kind == "daily" else 7
            found = [c for c in codes_mod.recent(state, tz, codes_cfg, days_back=0, days_ahead=ahead)
                     if (c.day or "") >= start.isoformat()]
            if found:
                parts.append(tr("🔑 <b>签到码</b>\n", "🔑 <b>Attendance codes</b>\n") + "\n".join(
                    f"• {esc(c.day or '')} {esc(c.time or '')} {esc(c.unit)} {esc(c.kind.title())} {c.number:02d} → "
                    f"<code>{esc(c.code)}</code>"
                    + (tr("  <i>⚠️ 图片识别可能有误，详见 /code</i>", "  <i>⚠️ read from an image, may be wrong: see /code</i>")
                       if c.raw else "") for c in found))
        except Exception:
            pass

    # deadlines: daily = next 48h, weekly = next 7 days; done and not-done shown in separate groups
    horizon = now + (timedelta(hours=48) if kind == "daily" else timedelta(days=8))
    dl = [d for d in deadlines(state, tz) if now <= d["when"] <= horizon]
    if live_due is not None:  # the fresh Moodle list says what is still open
        live_ids = {f"moodle-{x.get('id')}" for x in live_due}
        for d in dl:
            if d["uid"].startswith("moodle-"):
                d["done"] = d["uid"] not in live_ids
    parts.append(task_block(dl, now, esc,
                            tr("⏰ <b>48 小时内截止</b>", "⏰ <b>Due in 48 h</b>") if kind == "daily" else tr("⏰ <b>本周截止</b>", "⏰ <b>Due this week</b>"),
                            tr("48 小时内没有截止 ✨", "Nothing due in 48 h ✨") if kind == "daily" else tr("下周没有截止 ✨", "Nothing due next week ✨")))

    # exams in the next 30 days (from the student portal), with a countdown
    try:
        import portal
        soon = [x for x in portal.upcoming(state, tz)
                if datetime.fromisoformat(x["start"]) <= now + timedelta(days=30)]
        if soon:
            parts.append(tr("🎓 <b>考试倒计时</b>\n", "🎓 <b>Exam countdown</b>\n") + "\n".join(portal.fmt_exam(x, esc, now) for x in soon))
    except Exception:
        pass

    # unfinished Ed lessons: counts up front, the links folded (the full list ran to thousands of chars)
    todo = unfinished_lessons(state, tz)
    if todo:
        behind = [x for x in todo if x["behind"]]
        per_unit: dict[str, int] = {}
        for x in todo:
            per_unit[x["unit"]] = per_unit.get(x["unit"], 0) + 1
        head = (tr(f"📘 <b>Ed 未完成 Lesson · {len(todo)} 个</b>", f"📘 <b>Unfinished Ed lessons · {len(todo)}</b>")
                + (tr(f"（⚠️ {len(behind)} 个开放超过一周）", f" (⚠️ {len(behind)} open for over a week)") if behind else "")
                + "\n" + " · ".join(tr(f"{esc(u)} {n} 个", f"{esc(u)} {n}") for u, n in per_unit.items()))
        cap = 5 if kind == "daily" else 8
        shown = (behind or todo)[:cap]
        lines = [f'{"⚠️" if x["behind"] else "•"} <b>{esc(x["unit"])}</b> <a href="{esc(x["url"])}">{esc(x["title"])}</a>'
                 + (tr("（已开始）", " (started)") if x["status"] == "attempted" else "") for x in shown]
        rest = len(behind or todo) - len(shown)
        if rest > 0:
            lines.append(tr(f"… 还有 {rest} 个，去 Ed 查看", f"… and {rest} more on Ed"))
        parts.append(head + "\n" + fold(lines, tr("最该补的几个（点开）", "Most overdue (tap to open)") if behind
                                         else tr("列表（点开）", "List (tap to open)")))

    if kind == "weekly":
        block = grade_block(state, weights or {}, esc)
        if block:
            parts.append(block)

    if notes:
        parts.append("\n".join(n if n[:1] in "🔐ℹ⚠" else "ℹ️ " + n for n in notes))
    return "\n\n".join(parts)


# ---------------------------------------------------------------- iCalendar

def _ics_escape(text: Any) -> str:
    return (str(text).replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n"))


def _fold(line: str) -> str:
    out, raw = [], line.encode("utf-8")
    while len(raw) > 73:
        cut = 73
        while (raw[cut] & 0xC0) == 0x80:  # don't split a UTF-8 sequence
            cut -= 1
        out.append(raw[:cut].decode())
        raw = raw[cut:]
    out.append(raw.decode())
    return "\r\n ".join(out)


def _utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def build_ics(state, tz, extra: list[str] | None = None) -> str:
    """Deadlines (Moodle, Ed lessons, OnTrack target dates) and exams as an iCalendar feed, plus extensions' events."""
    stamp = _utc(datetime.now(tz))
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//monash-monitor//CN", "CALSCALE:GREGORIAN",
             "METHOD:PUBLISH", "X-WR-CALNAME:" + tr("Monash 截止与考试", "Monash deadlines and exams"), f"X-WR-TIMEZONE:{tz}",
             "REFRESH-INTERVAL;VALUE=DURATION:PT1H", "X-PUBLISHED-TTL:PT1H", *(extra or [])]

    try:
        import portal
        exams = portal.upcoming(state, tz)
    except Exception:
        exams = []
    for x in exams:
        uid = hashlib.sha1(str(x["id"]).encode()).hexdigest()
        lines += ["BEGIN:VEVENT", f"UID:exam-{uid}@monash-monitor", f"DTSTAMP:{stamp}",
                  f"DTSTART:{_utc(datetime.fromisoformat(x['start']))}", f"DTEND:{_utc(datetime.fromisoformat(x['end']))}",
                  _fold(f"SUMMARY:🎓 {_ics_escape(x['unit'])} {_ics_escape(x['kind'])}"),
                  *([_fold(f"LOCATION:{_ics_escape(x['location'])}")] if x.get("location") else []),
                  "CATEGORIES:Exam",
                  "BEGIN:VALARM", "ACTION:DISPLAY", "DESCRIPTION:" + tr("明天考试", "Exam tomorrow"), "TRIGGER:-P1D", "END:VALARM",
                  "END:VEVENT"]

    for d in deadlines(state, tz):
        start = d["when"] - timedelta(minutes=30)
        done = d.get("done") and d["when"] > datetime.now(tz)
        alarms = [] if done else [
            "BEGIN:VALARM", "ACTION:DISPLAY", "DESCRIPTION:" + tr("明天截止", "Due tomorrow"), "TRIGGER;RELATED=END:-P1D", "END:VALARM",
            "BEGIN:VALARM", "ACTION:DISPLAY", "DESCRIPTION:" + tr("3 小时后截止", "Due in 3 hours"), "TRIGGER;RELATED=END:-PT3H", "END:VALARM"]
        lines += ["BEGIN:VEVENT", f"UID:{d['uid']}@monash-monitor", f"DTSTAMP:{stamp}",
                  f"DTSTART:{_utc(start)}", f"DTEND:{_utc(d['when'])}",
                  _fold(f"SUMMARY:{'✅' if done else '⏰'} {_ics_escape(d['unit'])} {_ics_escape(d['title'])}"),
                  _fold("DESCRIPTION:" + tr("截止 ", "Due ") + f"{d['when']:%Y-%m-%d %H:%M}"
                        + (f"\\n{_ics_escape(d['url'])}" if d.get("url") else "")),
                  *([_fold(f"URL:{d['url']}")] if d.get("url") else []), "CATEGORIES:Deadline",
                  *alarms, "END:VEVENT"]
    lines.append("END:VCALENDAR")
    return "\r\n".join(lines) + "\r\n"


def write_ics(path: Path, content: str) -> bool:
    """Atomic write; returns True when the content changed."""
    path.parent.mkdir(parents=True, exist_ok=True)
    body = re.sub(r"DTSTAMP:\S+", "", content)
    if path.exists() and re.sub(r"DTSTAMP:\S+", "", path.read_bytes().decode("utf-8")) == body:
        return False
    tmp = path.with_suffix(".tmp")
    tmp.write_bytes(content.encode("utf-8"))  # keep CRLF line endings exactly
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)
    return True
