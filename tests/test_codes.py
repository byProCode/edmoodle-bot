"""Attendance-code reminders: parsing (including messy OCR of code tables), collection and pushes.

The tables below are shaped like real OCR output; every code in them is made up.
"""
import _src  # noqa: F401  (puts src/ on sys.path)
import json, tempfile, time, unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

import codes
import i18n
import monitor
import re

TZ = ZoneInfo("Asia/Kuala_Lumpur")
POSTED = int(datetime(2026, 11, 9, 8, tzinfo=TZ).timestamp())

WEEK3_WORKSHOP = "Workshop Monday, 9 Nov 01-P2 10:00AM 51734\nWorkshop eae 11 02 12:00PM 7KQWD\n"
WEEK3_APPLIED = ("Applied Wednesday, 11 05 3:00PM 3HMVA\nNov\nApplied Thursday,12Nov 06 8:00AM 4RTXN\n"
                 "Applied Thursday,12Nov 03 10:30AM KZPLM\nApplied Friday, 13 Nov 07 8:00AM 2WYBE\n")
WEEK1_WORKSHOP = "Workshop Tuesday, 27 Oct 01-P1 3:00PM H63JT\nWorksh Wednesday, 28 02 12:00PM\norkshop me nesday, 8NPRF\nCc\n"
WEEK1_APPLIED = "Applied Wednesday, 28 05 3:00PM 5CDKS\nOct\nApplied Thursday, 29 Oct O01 2:00PM TQWMB\n"
SEMINAR = "Seminar veeanescy 11 02 8:30AM MXRVA\nOV\n"


def parse(text):
    return {(c.kind, c.number): c for c in codes.parse_codes(text, "ABC1003", "t", POSTED, 2026, TZ)}


class RowParsing(unittest.TestCase):
    def test_garbled_date_does_not_become_the_class_number(self):
        got = parse(WEEK3_WORKSHOP)
        self.assertEqual(sorted(got), [("workshop", 1), ("workshop", 2)])  # not "workshop 11"
        self.assertEqual((got["workshop", 2].code, got["workshop", 2].time, got["workshop", 2].day), ("7KQWD", "12:00pm", "2026-11-11"))
        self.assertEqual((got["workshop", 1].code, got["workshop", 1].day), ("51734", "2026-11-09"))  # all-digit code kept
        got = parse(SEMINAR)
        self.assertEqual([(k, c.code, c.time) for k, c in got.items()], [(("seminar", 2), "MXRVA", "8:30am")])

    def test_wrapped_and_clipped_row(self):
        got = parse(WEEK1_WORKSHOP)
        self.assertEqual((got["workshop", 1].code, got["workshop", 1].day), ("H63JT", "2026-10-27"))
        self.assertEqual((got["workshop", 2].code, got["workshop", 2].time), ("8NPRF", "12:00pm"))
        self.assertEqual(len(got), 2)

    def test_applied_rows(self):
        got = parse(WEEK3_APPLIED)
        self.assertEqual({k: (c.code, c.day, c.time) for k, c in got.items()}, {
            ("applied", 5): ("3HMVA", "2026-11-11", "3:00pm"), ("applied", 6): ("4RTXN", "2026-11-12", "8:00am"),
            ("applied", 3): ("KZPLM", "2026-11-12", "10:30am"), ("applied", 7): ("2WYBE", "2026-11-13", "8:00am")})
        got = parse(WEEK1_APPLIED)
        self.assertEqual((got["applied", 5].code, got["applied", 5].day), ("5CDKS", "2026-10-28"))
        self.assertEqual(got["applied", 1].code, "TQWMB")  # "O01" read as class 1

    def test_plain_text_posts(self):
        got = parse("Applied 5: D4KP8\nWorkshop 2 - AB12C\nApplied 6:\nApplied 7: ZZ9ZZ")
        self.assertEqual({k: c.code for k, c in got.items()}, {("applied", 5): "D4KP8", ("workshop", 2): "AB12C", ("applied", 7): "ZZ9ZZ"})
        self.assertIsNone(got["applied", 5].time)

    def test_day_of_month_resolution(self):
        p = lambda y, m, d: int(datetime(y, m, d, 12, tzinfo=TZ).timestamp())  # noqa: E731
        self.assertEqual(codes.resolve_day_of_month(28, p(2026, 11, 9), tz=TZ), "2026-10-28")
        self.assertEqual(codes.resolve_day_of_month(2, p(2026, 11, 29), tz=TZ), "2026-12-02")
        self.assertIsNone(codes.resolve_day_of_month(25, p(2026, 11, 9), tz=TZ))


class Collection(unittest.TestCase):
    def test_moodle_image_post(self):
        news = {"news": [{"id": 101, "name": "Attendance Code (Week 1)", "unit_code": "ABC1004 - Semester 1 2026",
                          "post": {"time_created": 1793245425, "message_text": "Below are the codes\n[image] https://learning.monash.edu/a.png[image] https://learning.monash.edu/b.png\nThanks"}},
                         {"id": 1, "name": "Welcome", "unit_code": "ABC1004 - x", "post": {"message_text": "hi"}}]}
        ocr = {"https://learning.monash.edu/a.png": ["Seminar Wednesday, 28 02 8:30AM\nOni 9FHLU\nIc"],
               "https://learning.monash.edu/b.png": ["Applied Friday, 30 Oct 01 8:00AM RJNEX"]}
        with tempfile.TemporaryDirectory() as d:
            st = monitor.State(Path(d) / "s.db")
            with patch.object(codes, "fetch_image", lambda u: u.encode()), patch.object(codes, "ocr_texts", lambda data: ocr[data.decode()]), \
                    patch.object(codes, "ANNOUNCE_DAYS", 36500):  # the fixed dates above keep getting older
                got = codes.collect_moodle_codes({}, st, lambda c, timeout_seconds=120: news, None)
                self.assertEqual(sorted((c.kind, c.number, c.code) for c in got), [("applied", 1, "RJNEX"), ("seminar", 2, "9FHLU")])
                self.assertEqual(codes.collect_moodle_codes({}, st, lambda c, timeout_seconds=120: news, None), [])  # unchanged post

    def test_old_post_read_late_is_stored_but_not_announced(self):
        news = {"news": [{"id": 7, "name": "Attendance Code (Week 1)", "unit_code": "ABC1004 - x",
                          "post": {"time_created": 1793245425, "message_text": "Attendance codes\nApplied Friday, 30 Oct 01 8:00AM RJNEX"}}]}
        cmds = []
        def rj(cmd, timeout_seconds=120):
            cmds.append(cmd)
            return news
        with tempfile.TemporaryDirectory() as d:
            st = monitor.State(Path(d) / "s.db")
            with patch.object(codes, "ANNOUNCE_DAYS", -36500):  # whatever today is, the class counts as long past
                self.assertEqual(codes.collect_moodle_codes({}, st, rj, None), [])
            self.assertEqual([c.code for c in codes.stored_codes(st)], ["RJNEX"])
        self.assertIn("--limit", cmds[0])

    def test_vote_prefers_five_chars(self):
        with patch.object(codes, "fetch_image", lambda u: b"x"), patch.object(codes, "ocr_texts", lambda d: ["Applied 5 K7DHIX", "Applied 5 K7DHX"]):
            self.assertEqual(codes.codes_from_images(["u"], "U", "s", 0, 2026)[0].code, "K7DHX")

    def test_student_posts_are_ignored(self):
        def rj(cmd, timeout_seconds=120):
            if cmd[2] == "search":
                return [{"id": 7, "updatedAt": "2026-11-09T08:00:00Z"}]
            return {"number": 3, "type": "question", "userId": 9, "users": {"9": {"courseRole": "student"}},
                    "content": "<document><paragraph>Applied 5: D4KP8</paragraph></document>"}
        with tempfile.TemporaryDirectory() as d:
            st = monitor.State(Path(d) / "s.db")
            self.assertEqual(codes.collect_ed_codes({}, st, rj, [{"id": 1, "code": "ABC1003 - x"}], TZ), [])


class Pushes(unittest.TestCase):
    def run_check(self, cfg):
        today = datetime.now(TZ).date()
        def rj(cmd, timeout_seconds=120):
            if cmd[:3] == ["edstem", "threads", "search"]:
                return [{"id": 7, "updatedAt": "2026-11-09T08:00:00Z"}]
            if cmd[:3] == ["edstem", "threads", "show"]:
                return {"number": 12, "type": "announcement", "userId": 1, "users": {"1": {"courseRole": "admin"}},
                        "updatedAt": datetime.now(TZ).isoformat(),
                        "content": f"<document><paragraph>Applied {today.day} {today:%b} 05 3:00PM D4KP8</paragraph>"
                                   "<paragraph>Workshop 2 - AB12C</paragraph></document>"}
            if cmd[:2] == ["moodle", "news"]:
                return {"news": []}
            return []
        with tempfile.TemporaryDirectory() as d:
            st = monitor.State(Path(d) / "s.db")
            first = codes.check_codes(cfg, st, TZ, rj, [{"id": 1, "code": "ABC1003 - x"}], monitor.esc)
            again = codes.check_codes(cfg, st, TZ, rj, [{"id": 1, "code": "ABC1003 - x"}], monitor.esc)
            summary = codes.summary(st, TZ, cfg, monitor.esc)
        return first, again, summary

    def test_new_codes_pushed_once_and_listed(self):
        first, again, summary = self.run_check({})
        self.assertEqual(len(first), 2)
        self.assertIn("<code>D4KP8</code>", "\n".join(first)); self.assertIn("[签到码 ABC1003]", first[0])
        self.assertEqual(again, [])
        self.assertIn("D4KP8", summary); self.assertIn("AB12C", summary); self.assertIn("不会替你提交", summary)

    def test_classes_filter(self):
        first, _, summary = self.run_check({"classes": ["abc1003 Applied 05"]})
        self.assertEqual(len(first), 1); self.assertIn("D4KP8", first[0])
        self.assertNotIn("AB12C", summary)

    def test_never_touches_the_attendance_site(self):
        import inspect
        src = inspect.getsource(codes)
        self.assertNotIn("attendance.monash", src)
        self.assertNotIn("urlopen", src)  # only Ed / Moodle via the CLIs and media.fetch_image


class Commands(unittest.TestCase):
    def test_code_command_and_briefing(self):
        import bot, digest
        with tempfile.TemporaryDirectory() as d:
            st = monitor.State(Path(d) / "s.db")
            today = datetime.now(TZ).date().isoformat()
            c = codes.Code(unit="ABC1002", kind="applied", number=5, code="D4KP8", day=today, source="Ed ABC1002 #1",
                           posted=int(time.time()), time="3:00pm")
            st.put("codes:found", "k", codes.asdict(c)); st.commit()
            cfg = monitor.deep_merge(monitor.DEFAULT_CONFIG, {})
            self.assertIn("D4KP8", bot.HANDLERS["code"](cfg, TZ, st))
            self.assertIn("🔑 <b>签到码</b>", bot.cmd_today(cfg, TZ, st))
            self.assertNotIn("签到码", digest.briefing("daily", st, TZ, monitor.esc, codes_cfg={"enabled": False}))


class EditedPostRescan(unittest.TestCase):
    """An old post edited weeks later is re-scanned with the edit time as its post time: last week's
    code must neither be announced again nor be pinned on this week's class."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.st = monitor.State(Path(self.tmp.name) / "s.db")

    def tearDown(self):
        self.st.db.close()
        self.tmp.cleanup()

    def test_unplaceable_day_is_dropped_not_dayless(self):
        # a row for Wednesday 18 Nov, re-read from a post edited on 3 Dec (15 days later)
        posted = int(datetime(2026, 12, 3, 13, 40, tzinfo=TZ).timestamp())
        self.assertEqual(codes.parse_codes("Workshop wed 18 02 12:00PM K7Q2M\n", "ABC1002", "t", posted, 2026, TZ), [])

    def test_known_code_is_not_stored_again(self):
        old = codes.Code(unit="ABC1002", kind="workshop", number=2, code="K7Q2M", day="2026-11-18",
                         source="x", posted=1, time="12:00pm")
        self.assertTrue(codes.store_code(self.st, old))
        again = codes.Code(unit="ABC1002", kind="workshop", number=2, code="K7Q2M", day=None,
                           source="x", posted=2, time="12:00pm")
        self.assertFalse(codes.store_code(self.st, again))
        self.assertEqual(len(codes.stored_codes(self.st)), 1)
        new = codes.Code(unit="ABC1002", kind="workshop", number=2, code="H3VX8", day=None,
                         source="x", posted=3, time="12:00pm")
        self.assertTrue(codes.store_code(self.st, new))

    def test_day_of_month_does_not_roll_two_weeks_ahead(self):
        # "11" in a post edited on 27 Nov: 11 Nov is 16 days back, and 11 Dec (14 days ahead) must not be taken
        posted = int(datetime(2026, 11, 27, 12, 11, tzinfo=TZ).timestamp())
        self.assertIsNone(codes.resolve_day_of_month(11, posted, tz=TZ))
        posted = int(datetime(2026, 11, 20, 11, 48, tzinfo=TZ).timestamp())
        self.assertEqual(codes.resolve_day_of_month(18, posted, tz=TZ), "2026-11-18")


class OcrMisreads(unittest.TestCase):
    """Codes never use I, O, 0 or 1: one in a code read from an image is a misread (e.g. "JJ" read as "JI")."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.st = monitor.State(Path(self.tmp.name) / "s.db")

    def tearDown(self):
        i18n.set_language("zh-CN")
        self.st.db.close()
        self.tmp.cleanup()

    def image_code(self, text="Applied Friday, 30 Oct 05 10:00AM B4I2G"):
        with patch.object(codes, "fetch_image", lambda u: b"x"), patch.object(codes, "ocr_texts", lambda d: [text, text]):
            [c] = codes.codes_from_images(["https://x/i.png"], "ABC1002", "Moodle ABC1002（图片）", 1793000000, 2026, TZ)
        return c

    def test_readings(self):
        self.assertEqual(codes.readings("H8JIR")[0], "H8JJR")
        self.assertEqual(codes.readings("KBQXK"), ["KBQXK"])  # nothing suspect: left alone
        self.assertLessEqual(len(codes.readings("I1O0I")), codes.MAX_READINGS)
        self.assertEqual(codes.readings("H3O9P"), ["H3Q9P", "H3D9P", "H3C9P"])

    def test_image_misread_is_corrected_typed_code_is_not(self):
        c = self.image_code()
        self.assertEqual((c.code, c.raw), ("B4J2G", "B4I2G"))
        self.assertEqual(codes.other_readings(c), ["B4L2G", "B4T2G"])
        [typed] = codes.parse_codes("Applied Friday, 30 Oct 05 10:00AM B4I2G", "ABC1002", "Ed", 1793000000, 2026, TZ)
        self.assertEqual((typed.code, typed.raw, codes.other_readings(typed)), ("B4I2G", None, []))

    def test_push_and_code_list_explain_the_guess(self):
        c = self.image_code()
        self.assertTrue(codes.store_code(self.st, c))
        push = codes.fmt_code(c, monitor.esc)
        self.assertIn("<code>B4J2G</code>", push)
        self.assertIn("B4I2G", push); self.assertIn("B4L2G", push); self.assertIn("B4T2G", push)
        self.assertIn("图片识别有歧义", push)
        i18n.set_language("en")
        self.assertIn("may also be", codes.fmt_code(c, monitor.esc))
        self.assertIsNone(re.search(r"[一-鿿]", codes.fmt_code(c, monitor.esc).replace("（图片）", "")))
        with patch.object(codes, "datetime", wraps=datetime) as dt:
            dt.now.return_value = datetime(2026, 10, 30, 9, 0, tzinfo=TZ)
            listing = codes.summary(self.st, TZ, {}, monitor.esc)
        self.assertIn("B4J2G", listing); self.assertIn("may also be", listing)
        clean = codes.Code(unit="ABC1002", kind="applied", number=6, code="K7Q2M", day=None,
                           source="Moodle ABC1002 (image)", posted=1, time=None)
        self.assertNotIn("⚠️", codes.fmt_code(clean, monitor.esc))

    def test_old_stored_misread_is_corrected_and_not_announced_again(self):
        self.st.put("codes:found", "ABC1002|applied|5|2026-10-30|B4I2G", {
            "unit": "ABC1002", "kind": "applied", "number": 5, "code": "B4I2G", "day": "2026-10-30",
            "source": "Moodle ABC1002（图片）", "posted": 1793000000, "time": "10:00am"})
        [old] = codes.stored_codes(self.st)
        self.assertEqual((old.code, old.raw), ("B4J2G", "B4I2G"))
        self.assertFalse(codes.store_code(self.st, self.image_code()))  # the same image re-read: not new
        self.assertEqual(len(codes.stored_codes(self.st)), 1)


class CellReads(unittest.TestCase):
    """A code re-read on its own (ocr_cells) beats the page-wide OCR passes."""
    def read(self, page, cells):
        with patch.object(codes, "fetch_image", lambda u: b"x"), patch.object(codes, "ocr_texts", lambda d: [page, page]), \
                patch.object(codes, "ocr_cells", lambda d: cells):
            return codes.codes_from_images(["https://x/i.png"], "ABC1002", "Moodle ABC1002（图片）", 1793000000, 2026, TZ)

    def test_the_cell_wins_and_the_doubt_is_kept(self):
        [c] = self.read("Applied 5 KAWTR", "Applied 5 K4WTR")
        self.assertEqual((c.code, c.raw), ("K4WTR", "KAWTR"))

    def test_agreement_leaves_no_doubt(self):
        [c] = self.read("Applied 5 K4WTR", "Applied 5 K4WTR")
        self.assertEqual((c.code, c.raw), ("K4WTR", None))

    def test_no_cells_and_cell_only(self):
        self.assertEqual(self.read("Applied 5 K4WTR", None)[0].code, "K4WTR")
        self.assertEqual(self.read("", "Applied 5 K4WTR")[0].code, "K4WTR")

    def test_clipped_seminar(self):
        self.assertEqual([codes.norm_kind(k) for k in ("Semi", "eminar", "Seminar")], ["seminar"] * 3)


if __name__ == "__main__":
    unittest.main()
