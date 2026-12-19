"""Attendance-code reminders: find codes that staff post on Ed and Moodle, and push them to Telegram.

Reads staff threads on Ed that mention "attendance" (text, and table images read with tesseract
OCR) and Moodle announcements that mention it, extracts (unit, activity type, class number[, date],
code), stores them and sends each new code once. /code lists the recent ones.

This module only reads Ed and Moodle. It never opens the attendance site and never submits a code:
whether and when to submit one is up to you.
"""

from __future__ import annotations

import hashlib
import html
import json
import re
import subprocess
import sys
import tempfile
import time
from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from i18n import t
from media import MOODLE_IMAGE_RE, fetch_image, moodle_post_images

ACTIVITY = r"(Workshop|Applied|Seminar|Lecture|Tutorial|Laboratory|Lab|Studio|Practical|Pass)"
MONTHS = {m: i for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}
WEEKDAY = r"(?:Mon|Tue|Tues|Wed|Thu|Thur|Thurs|Fri|Sat|Sun)[a-z]*\.?"
# OCR of the code tables sometimes clips the first word of a row ("Worksh", "orkshop")
ROW_ACTIVITY = r"(Workshop|Worksh|orkshop|Applied|Seminar|Semi|eminar|Lecture|Tutorial|Laboratory|Lab|Studio|Practical|Pass)"
TIME_RE = r"(\d{1,2})[:.](\d{2})\s*([ap])\.?m\b\.?"
STOP_WORDS = {"AM", "PM", "OCT", "NOV", "DEC", "JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP",
              "WEEK", "CODE", "CODES", "CLASS", "ROOM"}



@dataclass
class Code:
    unit: str
    kind: str          # activity type, normalised (e.g. "applied")
    number: int
    code: str
    day: str | None    # ISO date if the source names one
    source: str        # where it came from (for messages)
    posted: int        # epoch seconds of the source post (for the validity window)
    time: str | None = None  # class time printed in the row ("12:00pm"), used to cross-check the match
    raw: str | None = None   # what OCR read, when `code` is a corrected reading of it (see readings)


# Attendance codes never use I, O, 0 or 1 (none appears in any code staff type out), so one of them in a
# code read from an image is a misread letter: Tesseract reads some fonts' "JJ" as "JI". Likeliest first.
MISREADS = {"I": "JLT", "1": "JL7", "O": "QDC", "0": "QDC"}
MAX_READINGS = 3
IMAGE_TAGS = ("（图片）", " (image)")  # the source suffix of codes read from images, in either language


def readings(code: str) -> list[str]:
    """What an OCR-read code may really be, likeliest first; [code] when nothing in it is suspect."""
    import itertools
    spots = [i for i, ch in enumerate(code) if ch in MISREADS]
    if not spots:
        return [code]
    out = []
    for picks in sorted(itertools.product(*(range(len(MISREADS[code[i]])) for i in spots)), key=lambda p: (sum(p), p)):
        chars = list(code)
        for i, k in zip(spots, picks):
            chars[i] = MISREADS[code[i]][k]
        out.append("".join(chars))
        if len(out) == MAX_READINGS:
            break
    return out


def from_image(c: "Code") -> bool:
    return any(c.source.endswith(tag) for tag in IMAGE_TAGS)


def corrected(c: "Code") -> "Code":
    """An image code holding a character codes never use: swap in the likeliest reading, keep OCR's in raw."""
    if c.raw is None and from_image(c):
        fixed = readings(c.code)[0]
        if fixed != c.code:
            c.raw, c.code = c.code, fixed
    return c


def other_readings(c: "Code") -> list[str]:
    """The other likely readings of a corrected image code (empty when the code was read cleanly)."""
    return [x for x in readings(c.raw) if x != c.code] if c.raw else []


def norm_kind(kind: str) -> str:
    kind = kind.lower()
    return {"laboratory": "lab", "worksh": "workshop", "orkshop": "workshop",
            "semi": "seminar", "eminar": "seminar"}.get(kind, kind)


def norm_time(text: str | None) -> str | None:
    """'12:00PM' / '12:00 pm' / '9.00 a.m.' → '12:00pm' / '9:00am'; None when there is no time."""
    m = re.search(TIME_RE, text or "", re.I)
    return f"{int(m.group(1))}:{m.group(2)}{m.group(3).lower()}m" if m else None


def _find_date(text: str, ref_year: int) -> str | None:
    def mk(day: str, month: str) -> str | None:
        try:
            return date(ref_year, MONTHS[month[:3].lower()], int(day)).isoformat()
        except (ValueError, KeyError):
            return None
    for m in re.finditer(r"(\d{1,2})(?:st|nd|rd|th)?\s*(?:of\s+)?([A-Za-z]{3,9})", text):
        if m.group(2)[:3].lower() in MONTHS and len(m.group(2)) in (3, 4) or m.group(2).lower() in (
                "january", "february", "march", "april", "june", "july", "august", "september",
                "october", "november", "december"):
            got = mk(m.group(1), m.group(2))
            if got:
                return got
    # "Wednesday, 28 ... Oct" (OCR moved the month to the next line)
    wd = re.search(rf"{WEEKDAY}\s*,?\s*(\d{{1,2}})\b", text, re.I)
    month = re.search(r"\b(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\b", text, re.I)
    if wd and month:
        return mk(wd.group(1), month.group(1))
    m = re.search(r"\b(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?\b", text)  # 30/10 style
    if m:
        try:
            return date(ref_year, int(m.group(2)), int(m.group(1))).isoformat()
        except ValueError:
            return None
    return None


def _parse_row(row: str, m: re.Match, ref_year: int) -> tuple[int, str, str | None, str | None] | None:
    rest = row[m.end():]
    day = _find_date(rest, ref_year)
    # Table rows read "<type> <weekday, date> <class no.> <time> <code>". OCR often garbles the
    # date cell ("Wednesday, 11 Nov" → "eae 11"), so never guess the class number from the first
    # small integer there: it is the cell right before the time ("02", "01-P2", "O01").
    tm = re.search(TIME_RE, rest, re.I)
    if tm:
        num = re.search(r"(?:^|[\s,;|])[Oo]?(\d{1,2})(?:-[A-Za-z0-9]{1,3})?\s*[|]?\s*$", rest[:tm.start()])
        if num:
            tokens = re.findall(r"(?<![A-Za-z0-9])([A-Z0-9]{4,8})(?![A-Za-z0-9])", rest[tm.end():])
            tokens = [t for t in tokens if t not in STOP_WORDS and (re.search(r"[A-Z]", t) or len(t) == 5)]
            if not tokens:
                return None
            found_day = _find_date(rest[:tm.start()], ref_year) or day
            if not found_day:
                # date cell garbled ("Wednesday, 18 Nov" → "vee 18"): keep the day of month, resolved
                # against the post date in parse_codes — a dayless code would match other weeks' classes
                doms = [d for d in re.findall(r"(?<!\d)(\d{1,2})(?!\d)", rest[:tm.start()][:num.start()]) if 1 <= int(d) <= 31]
                found_day = f"dom:{int(doms[-1])}" if doms else None
            return int(num.group(1)), tokens[-1], found_day, norm_time(tm.group(0))
    # remove dates and times so the class number is the first remaining small integer
    cleaned = re.sub(rf"{WEEKDAY}\s*,?\s*\d{{1,2}}(?:st|nd|rd|th)?(?:\s+[A-Za-z]{{3,9}})?", " ", rest, flags=re.I)
    cleaned = re.sub(r"\d{1,2}(?:st|nd|rd|th)?\s+(?:of\s+)?(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*", " ", cleaned, flags=re.I)
    cleaned = re.sub(r"\d{1,2}[:.]\d{2}\s*(?:[ap]\.?m\.?)?", " ", cleaned, flags=re.I)
    cleaned = re.sub(r"\b\d{1,2}\s*[ap]\.?m\b", " ", cleaned, flags=re.I)
    cleaned = re.sub(r"\b\d{1,2}/\d{1,2}(?:/\d{2,4})?\b", " ", cleaned)
    cleaned = re.sub(r"\b(?:week|wk|w)\s*\d{1,2}\b", " ", cleaned, flags=re.I)  # week numbers are not class numbers
    num = re.search(r"(?<![A-Za-z0-9])0?(\d{1,2})(?![A-Za-z0-9])", cleaned)
    if not num:
        return None
    after = cleaned[num.end():]
    tokens = re.findall(r"(?<![A-Za-z0-9])([A-Z0-9]{4,8})(?![A-Za-z0-9])", after)
    tokens = [t for t in tokens if t not in STOP_WORDS and not t.isdigit() and re.search(r"[A-Z]", t)]
    if not tokens:
        return None
    return int(num.group(1)), tokens[-1], day, norm_time(rest)


def resolve_day_of_month(dom: int, posted: int, max_days: int = 14, tz=None, ahead_days: int = 7) -> str | None:
    """The date nearest the post (codes are posted shortly before or after the class) with that day of month.

    Up to max_days back but only ahead_days forward: a table lists this week's or last week's classes,
    never ones two weeks away (an old post edited later would otherwise roll "11" over to next month)."""
    base = datetime.fromtimestamp(posted, tz).date()  # tz = the configured zone (None: server local time)
    best = None
    for shift in (-1, 0, 1):
        y, mth = base.year + (base.month - 1 + shift) // 12, (base.month - 1 + shift) % 12 + 1
        try:
            cand = date(y, mth, dom)
        except ValueError:
            continue
        if -max_days <= (cand - base).days <= ahead_days and (best is None or abs((cand - base).days) < abs((best - base).days)):
            best = cand
    return best.isoformat() if best else None


def parse_codes(text: str, unit: str, source: str, posted: int, ref_year: int, tz=None) -> list[Code]:
    """Extract codes from free text or OCR output.

    Handles both "Applied 5: D4KP8" and table rows such as
    "Applied Friday, 30 Oct 05 10:00AM H2MQZ". OCR often wraps a cell onto the
    next line ("Wednesday, 28" / "Oct 9FHLU"), so a row without a code borrows up
    to two following lines that do not start another row.
    """
    found: list[Code] = []
    lines = [l.strip() for l in text.replace("\r", "").split("\n")]
    for i, line in enumerate(lines):
        m = re.search(ROW_ACTIVITY, line, re.I)
        if not m:
            continue
        has_time = bool(re.search(TIME_RE, line, re.I))
        parsed = None
        for extra in range(0, 3):
            tail = []
            for nxt in lines[i + 1:i + 1 + extra]:
                if not nxt:
                    break
                # another row starts here — unless this row already has its time and the next line
                # has none: then it is this row's cell that wrapped ("Worksh … 12:00PM" / "orkshop … 8NPRF")
                if re.search(ROW_ACTIVITY, nxt, re.I) and (re.search(TIME_RE, nxt, re.I) or not has_time):
                    break
                tail.append(nxt)
            if len(tail) < extra:
                break
            row = " ".join([line] + tail)
            parsed = _parse_row(row, re.search(ROW_ACTIVITY, row, re.I), ref_year)
            if parsed:
                break
        if not parsed:
            continue
        number, code, day, when = parsed
        if (day is None or day.startswith("dom:")) and i + 1 < len(lines) and re.fullmatch(r"[A-Za-z]{3,9}", lines[i + 1] or ""):
            day = _find_date(line[m.end():] + " " + lines[i + 1], ref_year) or day  # month wrapped onto next line
        if day and day.startswith("dom:"):
            day = resolve_day_of_month(int(day[4:]), posted, tz=tz)
            if day is None:
                # the row names a day but it can't be placed (e.g. an old post edited weeks later, so the
                # post time is far from the class): never fall back to "dayless", which would pin last
                # week's code on this week's class
                continue
        found.append(Code(unit=unit, kind=norm_kind(m.group(1)), number=number, code=code, day=day,
                          source=source, posted=posted, time=when))
    # de-duplicate (same unit/kind/number/day keeps the last occurrence)
    unique: dict[tuple, Code] = {}
    for c in found:
        unique[(c.unit, c.kind, c.number, c.day)] = c
    return list(unique.values())


def ocr_texts(data: bytes | None) -> list[str]:
    """OCR the image as-is and enlarged 2x (small screenshots read much better enlarged)."""
    if not data:
        return []
    texts = []
    with tempfile.TemporaryDirectory() as tmp:
        variants = [Path(tmp) / "orig"]
        variants[0].write_bytes(data)
        try:
            from PIL import Image, ImageOps
            im = Image.open(variants[0])
            im = ImageOps.grayscale(im.convert("RGB"))
            big = im.resize((im.width * 2, im.height * 2), Image.LANCZOS)
            path = Path(tmp) / "big.png"
            big.save(path)
            variants.insert(0, path)  # enlarged first: preferred on ties
        except Exception:
            pass
        for path in variants:
            try:
                out = subprocess.run(["tesseract", str(path), "-", "--psm", "6"], capture_output=True,
                                     text=True, timeout=90, check=False)
                texts.append(out.stdout)
            except Exception as exc:
                print(f"WARN ocr: {type(exc).__name__}", file=sys.stderr)
    return texts


CODE_ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"  # what the site issues (see MISREADS)
CELL_CODE_RE = re.compile(f"[{CODE_ALPHABET}]{{5}}")


def _tesseract(image, *args: str) -> str:
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "i.png"
        image.save(path)
        return subprocess.run(["tesseract", str(path), "-", *args], capture_output=True, text=True,
                              timeout=90, check=False).stdout


def ocr_cells(data: bytes | None) -> str | None:
    """The page read again with every code-like word re-read on its own.

    Read with the rest of a table, a code in a cell whose row wraps onto two lines ("Wednesday, 16" /
    "Dec") sits off the row's baseline and comes out wrong ("K4WTR" as "KAWTR") or as junk ("7M9ZJ"
    as "oM97)"). Cut out on its own, enlarged and limited to the code alphabet, it reads right.
    """
    if not data:
        return None
    try:
        import io
        from PIL import Image, ImageOps
        im = ImageOps.grayscale(Image.open(io.BytesIO(data)).convert("RGB"))
        big = im.resize((im.width * 2, im.height * 2), Image.LANCZOS)
        lines: dict[tuple, list[str]] = {}
        for row in _tesseract(big, "--psm", "6", "tsv").splitlines()[1:]:
            col = row.split("\t")
            if len(col) < 12 or not col[11].strip():
                continue
            word = col[11].strip()
            bare = word.strip(".,;:()[]{}|'\"")
            if (4 <= len(bare) <= 6 and bare.isalnum() and ":" not in word
                    and (any(ch.isdigit() for ch in bare) or bare.isupper())):
                left, top, width, height = (int(x) for x in col[6:10])
                pad = 12
                cell = big.crop((max(0, left - pad), max(0, top - pad),
                                 min(big.width, left + width + pad), min(big.height, top + height + pad)))
                cell = cell.resize((cell.width * 2, cell.height * 2), Image.LANCZOS)
                again = _tesseract(cell, "--psm", "7", "-c", f"tessedit_char_whitelist={CODE_ALPHABET}").strip()
                if CELL_CODE_RE.fullmatch(again):
                    word = again
            lines.setdefault((col[2], col[3], col[4]), []).append(word)
        return "\n".join(" ".join(words) for words in lines.values())
    except Exception as exc:
        print(f"WARN ocr cells: {type(exc).__name__}", file=sys.stderr)
        return None


def codes_from_images(urls: list[str], unit: str, source: str, posted: int, ref_year: int, tz=None) -> list["Code"]:
    """Parse every OCR pass and vote; prefer the usual 5-character code when passes disagree.

    A code re-read on its own (ocr_cells) wins over the page-wide reads; when they disagree, what the
    page-wide read saw is kept in `raw`, so the reminder says the image was hard to read."""
    from collections import defaultdict
    merged: list[Code] = []
    for url in urls:
        data = fetch_image(url)
        votes: dict[tuple, list[Code]] = defaultdict(list)
        for text in ocr_texts(data):
            for c in parse_codes(text, unit, source, posted, ref_year, tz):
                votes[(c.kind, c.number, c.day)].append(c)
        cells = {(c.kind, c.number, c.day): c for c in parse_codes(ocr_cells(data) or "", unit, source, posted, ref_year, tz)
                 if CELL_CODE_RE.fullmatch(c.code)}
        for key in [*votes, *(k for k in cells if k not in votes)]:
            options, cell = votes.get(key, []), cells.get(key)
            best = None
            if options:
                ranked = sorted(options, key=lambda c: (-sum(o.code == c.code for o in options),
                                                        len(c.code) != 5, options.index(c)))
                best = corrected(ranked[0])  # typed codes (parse_codes) are never rewritten
            if cell:
                if best and best.code != cell.code:
                    cell.raw = best.raw or best.code
                best = cell
            merged.append(best)
    return merged


def html_to_text(content: str) -> str:
    text = re.sub(r"<break\s*/?>|<br\s*/?>", "\n", content or "", flags=re.I)
    text = re.sub(r"</(paragraph|p|li|tr|div|heading)>", "\n", text, flags=re.I)
    text = re.sub(r"</t[dh]>", " ", text, flags=re.I)
    text = re.sub(r"<[^>]+>", "", text)
    return html.unescape(text)


def _epoch(value: Any) -> int:
    try:
        return int(datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp())
    except Exception:
        return int(time.time())



def unit_label(value: Any, fallback: str) -> str:
    """'ABC1001 - Semester 1 2026' -> 'ABC1001'; empty or missing -> fallback."""
    parts = str(value or "").split()
    return parts[0].upper() if parts else fallback


def store_code(state, c: Code) -> bool:
    """Store a newly seen code; False if it is already known.

    A code is only ever valid for one meeting, so the same code for the same class seen again
    (an edited post re-scanned, the image re-read, a different date guess) is the old one, not new:
    never store or announce it a second time.
    """
    mine = {c.code, c.raw} - {None}
    for (d,) in state.db.execute("SELECT data FROM items WHERE source='codes:found'"):
        o = corrected(Code(**json.loads(d)))  # a row stored before misreads were corrected still counts
        if (o.unit, o.kind, o.number) == (c.unit, c.kind, c.number) and mine & ({o.code, o.raw} - {None}):
            return False
    state.put("codes:found", f"{c.unit}|{c.kind}|{c.number}|{c.day or ''}|{c.code}", asdict(c))
    return True


def _store(state, codes: list[Code]) -> list[Code]:
    return [c for c in codes if store_code(state, c)]


def collect_ed_codes(cfg: dict, state, run_json: Callable, units: list[dict], tz) -> list[Code]:
    """Scan staff threads that mention attendance (re-scanned when edited); return codes not seen before."""
    found: list[Code] = []
    for unit in units:
        uid = unit["id"]
        short = unit_label(unit.get("code") or unit.get("name"), f"Ed {uid}")
        threads = run_json(["edstem", "threads", "search", str(uid), "attendance", "--since", "21d",
                            "--limit", "10", "--json"])
        threads = threads if isinstance(threads, list) else threads.get("items", []) if isinstance(threads, dict) else []
        for thread in threads:
            tid = str(thread.get("id"))
            stamp = str(thread.get("updatedAt") or thread.get("createdAt") or "")
            seen = state.get("codes:posts", f"ed-{tid}")
            if seen and seen[1].get("stamp") == stamp:
                continue
            detail = run_json(["edstem", "threads", "show", tid, "--include-html", "--json"])
            if not isinstance(detail, dict):
                continue
            user = (detail.get("users") or {}).get(str(detail.get("userId")), {})
            staff = detail.get("type") == "announcement" or (user.get("courseRole") not in (None, "student"))
            codes: list[Code] = []
            if staff:  # only staff posts: a student's guess is not a code
                posted = _epoch(detail.get("updatedAt") or detail.get("createdAt"))
                ref_year = datetime.fromtimestamp(posted, tz).year
                text = html_to_text(detail.get("content") or "") or detail.get("document") or ""
                source = f"Ed {short} #{detail.get('number')}"
                codes += parse_codes(text, short, source, posted, ref_year, tz)
                if cfg.get("ocr", True):
                    srcs = [html.unescape(x) for x in re.findall(r'<image[^>]*src="([^"]+)"', detail.get("content") or "")]
                    codes += codes_from_images(srcs, short, source + t("（图片）", " (image)"), posted, ref_year, tz)
            found += _store(state, codes)
            state.put("codes:posts", f"ed-{tid}", {"stamp": stamp, "codes": len(codes)})
    return found


ANNOUNCE_DAYS = 14  # codes for older classes (an old post read late) are stored, not announced


def collect_moodle_codes(cfg: dict, state, run_json: Callable, tz) -> list[Code]:
    """Codes in Moodle announcements (text or images), re-scanned when a post changes."""
    found: list[Code] = []
    payload = run_json(["moodle", "news", "--limit", "10", "--json"])  # the default is only 5
    items = payload.get("news", []) if isinstance(payload, dict) else payload if isinstance(payload, list) else []
    for n in items:
        post = n.get("post") if isinstance(n.get("post"), dict) else {}
        body = str(post.get("message_text") or "")
        title = str(n.get("name") or "")
        if "attendance" not in (title + " " + body).lower():
            continue
        stamp = hashlib.sha1((title + body).encode()).hexdigest()[:12]
        key = f"moodle-{n.get('id')}"
        seen = state.get("codes:posts", key)
        if seen and seen[1].get("stamp") == stamp:
            continue
        unit = unit_label(n.get("unit_code"), "Moodle")
        posted = int(post.get("time_created") or time.time())
        ref_year = datetime.fromtimestamp(posted, tz).year
        source = t(f"Moodle {unit} 公告", f"Moodle {unit} announcement")
        codes = parse_codes(MOODLE_IMAGE_RE.sub(" ", body), unit, source, posted, ref_year, tz)
        if cfg.get("ocr", True):
            codes += codes_from_images(moodle_post_images(body), unit, source + t("（图片）", " (image)"), posted, ref_year, tz)
        oldest = datetime.now(tz).date() - timedelta(days=ANNOUNCE_DAYS)
        found += [c for c in _store(state, codes)
                  if (date.fromisoformat(c.day) if c.day else datetime.fromtimestamp(posted, tz).date()) >= oldest]
        state.put("codes:posts", key, {"stamp": stamp, "codes": len(codes)})
    return found


def _class_filter(cfg: dict) -> set[tuple[str, str, int]] | None:
    """config codes.classes ["ABC1001 applied 5", …] → {(unit, kind, number)}; None = every class."""
    out = set()
    for entry in cfg.get("classes") or []:
        m = re.fullmatch(r"\s*(\S+)\s+([A-Za-z]+)\s*0*(\d{1,2})\s*", str(entry))
        if m:
            out.add((m.group(1).upper(), norm_kind(m.group(2)), int(m.group(3))))
    return out or None


def is_mine(c: Code, cfg: dict) -> bool:
    mine = _class_filter(cfg)
    return mine is None or (c.unit.upper(), c.kind, c.number) in mine


def fmt_code(c: Code, esc: Callable) -> str:
    when = " · ".join(x for x in (c.day, c.time) if x)
    return (t(f"🔑 <b>[签到码 {esc(c.unit)}]</b>", f"🔑 <b>[Attendance code {esc(c.unit)}]</b>")
            + f" {esc(c.kind.title())} {c.number:02d}"
            f"{' · ' + esc(when) if when else ''} → <code>{esc(c.code)}</code>" + misread_note(c, esc))


def check_codes(cfg: dict, state, tz, run_json: Callable, units: list[dict], esc: Callable) -> list[str]:
    """Monitor check: push every new code for your classes (all classes unless codes.classes is set)."""
    fresh: list[Code] = []
    # A login failure is already reported by the Ed / Moodle checks themselves: don't alert twice.
    try:
        fresh += collect_ed_codes(cfg, state, run_json, units, tz)
    except Exception as exc:
        if type(exc).__name__ != "AuthFailure":
            raise
        print("WARN ed codes: login failed", file=sys.stderr)
    try:
        if cfg.get("moodle", True):
            fresh += collect_moodle_codes(cfg, state, run_json, tz)
    except Exception as exc:
        print(f"WARN moodle codes: {type(exc).__name__}", file=sys.stderr)
    return [fmt_code(c, esc) for c in fresh if is_mine(c, cfg)]


def stored_codes(state) -> list[Code]:
    rows = state.db.execute("SELECT data FROM items WHERE source='codes:found'").fetchall()
    return [corrected(Code(**json.loads(r[0]))) for r in rows]  # rows stored before the fix are corrected on read


def misread_note(c: Code, esc: Callable) -> str:
    """A line under a corrected image code: what OCR saw and what else it may be."""
    if not c.raw:
        return ""
    alt = t("、", ", ").join(f"<code>{esc(x)}</code>" for x in other_readings(c))
    return t(f"\n   <i>⚠️ 图片识别有歧义：原文读成 {esc(c.raw)}，已改成最可能的写法"
             + (f"；也可能是 {alt}" if alt else "") + "。请对照原帖确认</i>",
             f"\n   <i>⚠️ The image was hard to read: OCR saw {esc(c.raw)}, shown as the likeliest code"
             + (f"; it may also be {alt}" if alt else "") + ". Check the original post</i>")


def recent(state, tz, cfg: dict, days_back: int = 3, days_ahead: int = 7) -> list[Code]:
    """Codes for classes from `days_back` days ago to `days_ahead` days ahead (undated ones: posted in that window)."""
    today = datetime.now(tz).date()
    out = []
    for c in stored_codes(state):
        if not is_mine(c, cfg):
            continue
        try:
            d = date.fromisoformat(c.day) if c.day else datetime.fromtimestamp(c.posted, tz).date()
        except ValueError:
            continue
        if today - timedelta(days=days_back) <= d <= today + timedelta(days=days_ahead):
            out.append(c)
    return sorted(out, key=lambda c: (c.day or datetime.fromtimestamp(c.posted, tz).date().isoformat(),
                                      norm_time(c.time) or "", c.unit, c.kind, c.number))


def summary(state, tz, cfg: dict, esc: Callable) -> str:
    """/code: recent codes grouped by day."""
    codes = recent(state, tz, cfg)
    if not codes:
        return t("🔑 <b>签到码</b>\n近期没有找到签到码（只读 Ed 和 Moodle 上教职人员发的帖子）",
                 "🔑 <b>Attendance codes</b>\nNo recent codes found (only staff posts on Ed and Moodle are read)")
    out, last = [t("🔑 <b>签到码</b> · 前 3 天到后 7 天", "🔑 <b>Attendance codes</b> · last 3 to next 7 days")], None
    for c in codes:
        day = c.day or f"{datetime.fromtimestamp(c.posted, tz):%Y-%m-%d}" + t("（发布日）", " (posted)")
        if day != last:
            out.append(f"\n<b>{esc(day)}</b>")
            last = day
        out.append(f"{esc(c.time or '')} {esc(c.unit)} {esc(c.kind.title())} {c.number:02d} → "
                   f"<code>{esc(c.code)}</code>  <i>{esc(c.source)}</i>" + misread_note(c, esc))
    out.append(t("\n<i>只提醒，不会替你提交。</i>", "\n<i>Reminder only: nothing is submitted for you.</i>"))
    return "\n".join(out)
