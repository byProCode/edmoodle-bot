import _src  # noqa: F401  (puts src/ on sys.path)
import json, os, tempfile, time, unittest
from pathlib import Path
from unittest.mock import Mock, patch
import monitor, health, digest

os.environ.setdefault("TELEGRAM_CHAT_ID", "123456789")
import bot


class Submission(unittest.TestCase):
    def check(self, item):
        with patch.object(monitor, "run_json", lambda c, timeout_seconds=90: {"item": item}):
            return monitor.submission_status({"activity_id": 1})

    def test_variants(self):
        self.assertEqual(self.check({"type": "assign", "submission_status": "No submissions have been made yet"}),
                         (False, "还没有提交"))
        self.assertIn("草稿", self.check({"type": "assign", "submission_state": "draft", "submission_status": "Draft (not submitted)"})[1])
        self.assertEqual(self.check({"type": "assign", "submission_status": "Submitted for grading"}), (True, ""))
        self.assertEqual(self.check({"type": "quiz", "completion": 1}), (True, ""))
        self.assertEqual(self.check({"type": "quiz", "completion": 0}), (False, "还没有完成"))

    def test_reminder_skips_done_and_warns_open(self):
        with tempfile.TemporaryDirectory() as d:
            st = monitor.State(Path(d) / "s.db")
            due = [{"id": 1, "activity_id": 11, "name": "Quiz A", "type": "quiz", "unit_code": "ABC1003 - x", "due_at": int(time.time()) + 5 * 3600},
                   {"id": 2, "activity_id": 22, "name": "A1", "type": "assign", "unit_code": "ABC1003 - x", "due_at": int(time.time()) + 5 * 3600}]
            def rj(cmd, timeout_seconds=120):
                j = " ".join(cmd)
                if j.startswith("moodle due"): return {"due": due}
                if "activities show 11" in j: return {"item": {"type": "quiz", "completion": 1}}
                if "activities show 22" in j: return {"item": {"type": "assign", "submission_state": "draft", "submission_status": "Draft (not submitted)"}}
                return []
            with patch.object(monitor, "run_json", rj):
                cfg = {"keepalive": False, "news": False, "grades": False, "materials": False}
                monitor.check_moodle(cfg, st, monitor.ZoneInfo("Asia/Kuala_Lumpur"))  # baseline
                for k in list(st.db.execute("select name from flags where name like 'remind:%'")):
                    st.clear_flag(k[0])
                lines = monitor.check_moodle(cfg, st, monitor.ZoneInfo("Asia/Kuala_Lumpur"))
            text = "\n".join(lines)
            self.assertNotIn("Quiz A", text)
            self.assertIn("A1", text); self.assertIn("草稿", text); self.assertIn("⚠️", text)


class CutOffLists(unittest.TestCase):
    """moodle-cli returns 20 rows by default; a task missing from a cut-off list is not finished work."""
    TZ = monitor.ZoneInfo("Asia/Kuala_Lumpur")
    CFG = {"keepalive": False, "news": False, "grades": False, "materials": False, "reminder_hours": []}

    def tasks(self, n):
        return [{"id": i, "activity_id": i, "name": f"Task {i}", "type": "quiz", "unit_code": "ABC1001 - x",
                 "due_at": int(time.time()) + 10 * 86400 + i} for i in range(1, n + 1)]

    def cli(self, tasks, cap=10 ** 6):
        """Behaves like moodle-cli: --limit rows (20 by default, at most `cap`) plus the real total."""
        def run(cmd, timeout_seconds=120):
            if cmd[:2] == ["moodle", "due"]:
                monitor.validate_command(cmd)
                limit = int(cmd[cmd.index("--limit") + 1]) if "--limit" in cmd else 20
                return {"due": tasks[:min(limit, cap)], "total": len(tasks)}
            return {}
        return run

    def open_titles(self, st):
        import digest
        return {d["title"] for d in digest.deadlines(st, self.TZ) if not d["done"]}

    def test_more_than_twenty_tasks_are_all_open(self):
        with tempfile.TemporaryDirectory() as d:
            st = monitor.State(Path(d) / "s.db")
            with patch.object(monitor, "run_json", self.cli(self.tasks(27))):
                monitor.check_moodle(self.CFG, st, self.TZ)
            self.assertEqual(len(self.open_titles(st)), 27)

    def test_cut_off_list_does_not_finish_tasks(self):
        with tempfile.TemporaryDirectory() as d:
            st = monitor.State(Path(d) / "s.db")
            with patch.object(monitor, "run_json", self.cli(self.tasks(27))):
                monitor.check_moodle(self.CFG, st, self.TZ)
            with patch.object(monitor, "run_json", self.cli(self.tasks(27), cap=20)):
                monitor.check_moodle(self.CFG, st, self.TZ)
            self.assertEqual(len(self.open_titles(st)), 27)
            with patch.object(monitor, "run_json", self.cli(self.tasks(5))):  # a complete list still finishes tasks
                monitor.check_moodle(self.CFG, st, self.TZ)
            self.assertEqual(len(self.open_titles(st)), 5)

    def test_old_announcement_seen_late_is_not_pushed(self):
        def post(i, age):
            return {"id": i, "name": f"Post {i}", "unit_code": "ABC1001 - x",
                    "post": {"time_created": int(time.time()) - age, "message_text": "hello"}}
        news = [post(1, 60)]
        with tempfile.TemporaryDirectory() as d:
            st = monitor.State(Path(d) / "s.db")
            run = lambda cmd, timeout_seconds=120: {"news": news} if cmd[:2] == ["moodle", "news"] else {}
            with patch.object(monitor, "run_json", run):
                monitor.check_moodle({**self.CFG, "news": True, "images": False}, st, self.TZ)
                news += [post(2, 60), post(3, 30 * 86400)]
                text = "\n".join(monitor.check_moodle({**self.CFG, "news": True, "images": False}, st, self.TZ))
        self.assertIn("Post 2", text)
        self.assertNotIn("Post 3", text)

    def test_briefing_ignores_a_cut_off_list(self):
        """With a partial live list nothing can be called finished: the briefing uses the last check instead."""
        import digest
        seen = []
        with tempfile.TemporaryDirectory() as d:
            cfg = Path(d) / "c.json"; cfg.write_text("{}")
            for cap in (10 ** 6, 20):
                with patch.object(monitor, "run_json", self.cli(self.tasks(27), cap)), \
                        patch.object(digest, "briefing", lambda *a, **k: seen.append(a[4]) or "x"), \
                        patch.object(monitor, "telegram_send", lambda t: None):
                    monitor.send_briefing(cfg, Path(d) / "s.db", "weekly", False)
        self.assertEqual(len(seen[0]), 27)
        self.assertIsNone(seen[1])

    def test_sample_shows_the_newest_announcement_even_if_old(self):
        news = [{"id": 1, "name": "Old post", "unit_code": "ABC1001 - x",
                 "post": {"time_created": int(time.time()) - 30 * 86400, "message_text": "hello"}}]
        sent = []
        with tempfile.TemporaryDirectory() as d:
            cfg = Path(d) / "c.json"; cfg.write_text("{}")
            run = lambda cmd, timeout_seconds=120: {"news": news} if cmd[:2] == ["moodle", "news"] else []  # noqa: E731
            with patch.object(monitor, "run_json", run), patch.object(monitor, "telegram_send", sent.append):
                monitor.send_sample(cfg)
        self.assertIn("Old post", "\n".join(sent))


class Materials(unittest.TestCase):
    def test_new_material_once(self):
        with tempfile.TemporaryDirectory() as d:
            st = monitor.State(Path(d) / "s.db")
            acts = [{"id": 1, "name": "Announcements", "type": "forum"}, {"id": 2, "name": "Week 1 slides", "type": "resource"}]
            def rj(cmd, timeout_seconds=120):
                if cmd[:2] == ["moodle", "units"]: return [{"id": 2003, "code": "ABC1003 - October"}]
                return acts
            with patch.object(monitor, "run_json", rj):
                self.assertEqual(monitor.check_materials({"materials_minutes": 0, "files": False}, st, "https://m"), [])
                acts.append({"id": 3, "name": "Week 2 <slides>", "type": "resource"})
                acts.append({"id": 4, "name": "New forum", "type": "forum"})
                lines = monitor.check_materials({"materials_minutes": 0, "files": False}, st, "https://m")
            self.assertEqual(len(lines), 1)
            self.assertIn("Week 2 &lt;slides&gt;", lines[0]); self.assertIn("/mod/resource/view.php?id=3", lines[0])


class Health(unittest.TestCase):
    def test_alert_then_recover(self):
        with tempfile.TemporaryDirectory() as d:
            st = monitor.State(Path(d) / "s.db")
            with patch.object(health, "server_status", lambda cfg: [("disk", "硬盘已用 91%", False)]):
                self.assertEqual(len(health.check_server({}, st, monitor.esc)), 1)
                self.assertEqual(health.check_server({}, st, monitor.esc), [])  # throttled
            with patch.object(health, "server_status", lambda cfg: [("disk", "硬盘已用 50%", True)]):
                self.assertIn("已恢复", health.check_server({}, st, monitor.esc)[0])

    def test_login_line(self):
        line = health.login_line([("Moodle", True, "剩 3 小时"), ("Portal", False, "已过期"), ("Ed", True, "")], monitor.esc)
        self.assertIn("portal-login.sh", line); self.assertNotIn("moodle-login.sh", line)


class Bot(unittest.TestCase):
    def test_owner_only(self):
        ok = {"chat": {"id": 123456789, "type": "private"}, "from": {"id": 123456789, "username": "Owner_Name"}}
        with patch.dict(os.environ, {"TELEGRAM_CHAT_ID": "123456789"}):
            with patch.object(monitor, "ALLOWED_TELEGRAM_USERNAME", ""):  # chat id only
                self.assertTrue(bot.is_owner(ok))
                self.assertTrue(bot.is_owner({**ok, "from": {"id": 123456789, "username": "renamed"}}))
                self.assertFalse(bot.is_owner({**ok, "from": {"id": 5, "username": "Owner_Name"}}))
            with patch.object(monitor, "ALLOWED_TELEGRAM_USERNAME", "owner_name"):  # plus username lock
                self.assertTrue(bot.is_owner(ok))
                self.assertFalse(bot.is_owner({**ok, "from": {"id": 123456789, "username": "someone"}}))
                self.assertFalse(bot.is_owner({**ok, "chat": {"id": 5, "type": "private"}}))
                self.assertFalse(bot.is_owner({**ok, "chat": {"id": 123456789, "type": "group"}}))

    def test_commands_render(self):
        import test_digest
        with tempfile.TemporaryDirectory() as d:
            st = test_digest.make_state(d)
            cfg = monitor.deep_merge(monitor.DEFAULT_CONFIG, {})
            tz = test_digest.TZ
            for name in ("today", "week", "due", "code", "grades", "exams", "ontrack", "help"):
                out = bot.HANDLERS[name](cfg, tz, st)
                self.assertTrue(out and isinstance(out, str), name)
            self.assertIn("Quiz", bot.cmd_due(cfg, tz, st))
            for gone in ("att", "attweek"):  # no attendance-site features: rates, signed/not-signed report
                self.assertNotIn(gone, bot.HANDLERS)
            self.assertIn("不自动提交", bot.cmd_help(cfg, tz, st))


class AutoWeights(unittest.TestCase):
    def test_weight_in_name(self):
        with tempfile.TemporaryDirectory() as d:
            st = monitor.State(Path(d) / "s.db")
            st.put("moodle:grades", "a", {"unit": "ABC1003", "name": "Week 1 Pre-reading Quiz", "grade": "10", "range": "0–10"})
            st.put("moodle:grades", "b", {"unit": "ABC1003", "name": "Assessment 1 (Weight: 20%)", "grade": "6", "range": "0–10"})
            units, _ = digest.grade_summary(st, {})
            self.assertAlmostEqual(units[0]["mark"], 60.0); self.assertIn("20%", units[0]["basis"])


NETWORK = '{"ok": false, "error": {"code": "network", "message": "Failed to reach the Ed API: timeout"}}'


class ShortOutages(unittest.TestCase):
    """A site that is briefly slow is retried, and only reported once it stays down."""
    def done(self, code, out="", err=""):
        return Mock(returncode=code, stdout=out, stderr=err)

    def cli(self, *results):
        monitor._retries.clear()
        self.addCleanup(monitor._retries.clear)
        return (patch.object(monitor.subprocess, "run", side_effect=list(results)),
                patch.object(monitor.time, "sleep", lambda s: None))

    def test_network_error_is_tried_once_more(self):
        a, b = self.cli(self.done(1, err=NETWORK), self.done(0, "[1]"))
        with a as run, b:
            self.assertEqual(monitor.run_json(["edstem", "units", "--json"]), [1])
            self.assertEqual(run.call_count, 2)

    def test_other_errors_are_not_retried(self):
        for bad, kind in ((self.done(3), monitor.AuthFailure), (self.done(5, err="Ed API error (HTTP 410): Gone"), RuntimeError)):
            a, b = self.cli(bad)
            with a as run, b, self.assertRaises(kind) as ctx:
                monitor.run_json(["edstem", "units", "--json"])
            self.assertFalse(monitor.is_temporary(ctx.exception))
            self.assertEqual(run.call_count, 1)

    def test_retries_are_capped(self):
        a, b = self.cli(*[self.done(1, err=NETWORK)] * 40)
        with a as run, b:
            for _ in range(10):
                with self.assertRaises(monitor.TemporaryFailure):
                    monitor.run_json(["edstem", "units", "--json"])
            self.assertEqual(run.call_count, 10 + monitor.MAX_RETRIES)

    def test_which_errors_are_temporary(self):
        import subprocess, urllib.error
        http = lambda code: urllib.error.HTTPError("https://x.invalid", code, "x", {}, None)  # noqa: E731
        for exc in (http(503), http(429), urllib.error.URLError("x"), TimeoutError(), ConnectionResetError(),
                    subprocess.TimeoutExpired("edstem", 120), RuntimeError("OnTrack token exchange: HTTP 502")):
            self.assertTrue(monitor.is_temporary(exc), repr(exc))
        for exc in (http(404), monitor.AuthFailure("HTTP 503"), RuntimeError("invalid JSON"), KeyError("x")):
            self.assertFalse(monitor.is_temporary(exc), repr(exc))

    def run_checks(self, outcomes, **extra):
        """One (minute, exception or None) per run of the Ed check; returns what was sent."""
        start, sent = int(time.time()), []
        off = {n: {"enabled": False} for n in ("moodle", "codes", "calendar", "health", "ontrack", "exams")}
        with tempfile.TemporaryDirectory() as d:
            cfg, db = Path(d) / "c.json", Path(d) / "s.db"
            cfg.write_text(json.dumps({**off, **extra}))
            st = monitor.State(db); st.set_flag("online"); st.commit(); st.db.close()
            for minute, exc in outcomes:
                with patch.object(monitor, "check_ed", side_effect=exc, return_value=[]), \
                        patch.object(monitor.time, "time", lambda m=minute: start + m * 60), \
                        patch.object(monitor, "telegram_send", sent.append), patch.object(monitor, "flush_posts", lambda dry: 0):
                    monitor.monitor(cfg, db)
        return sent

    def test_a_flapping_site_stays_quiet(self):
        down = monitor.TemporaryFailure("x")
        self.assertEqual(self.run_checks([(0, down), (10, None), (20, down), (30, down), (40, None), (60, down)]), [])

    def test_a_lasting_outage_is_reported_once_and_so_is_its_end(self):
        down = monitor.TemporaryFailure("x")
        outcomes = [(m, down) for m in range(0, 70, 10)] + [(70, None), (80, None)]
        for lang, lasting, back in (("zh-CN", "30 分钟读不到", "已恢复正常"), ("en", "unreachable for about 30 min", "is working again")):
            self.addCleanup(monitor.i18n.set_language, "zh-CN")
            sent = self.run_checks(outcomes, language=lang)
            self.assertEqual(len(sent), 2, sent)
            self.assertIn(lasting, sent[0])
            self.assertIn(back, sent[1])

    def test_real_errors_are_reported_at_once(self):
        self.assertIn("检查失败", self.run_checks([(0, RuntimeError("invalid JSON"))])[0])
        self.assertIn("token 失效", self.run_checks([(0, monitor.AuthFailure("x"))])[0])


class ErrorNames(unittest.TestCase):
    def test_http_status_is_shown_but_never_the_url(self):
        import urllib.error
        exc = urllib.error.HTTPError("https://api.telegram.org/botSECRET/getChat", 502, "Bad Gateway", {}, None)
        self.assertEqual(monitor.err_name(exc), "HTTPError 502")
        self.assertEqual(monitor.err_name(TimeoutError("x")), "TimeoutError")


class GradesWithAClosedUnit(unittest.TestCase):
    FORBIDDEN = 'moodle grades list: exit 4: {"ok":false,"error":{"code":"not_found","message":"Sorry, but you do not currently have permissions to do that"}}'

    def report(self, uid, code, grade):
        return {"grades": [{"unit_id": uid, "code": code, "graded": 1, "items": [
            {"id": uid * 10, "name": "Quiz 1", "type": "quiz", "grade": grade, "range": "0-10"}]}]}

    def run_cli(self, fail_all_units=True, fail_one=None):
        calls = []
        def rj(cmd, timeout_seconds=120):
            calls.append(cmd)
            if cmd[:2] == ["moodle", "units"]:
                return {"units": [{"id": 1, "code": "ABC1001 - October"}, {"id": 2, "code": "Hub"},
                                  {"id": 3, "code": "ABC1003 - October"}]}
            if cmd[:3] == ["moodle", "grades", "list"]:
                unit = cmd[3] if cmd[3].isdigit() else None
                if unit is None:
                    if fail_all_units:
                        raise RuntimeError(self.FORBIDDEN)
                    return {"grades": self.report(1, "ABC1001", "8")["grades"] + self.report(3, "ABC1003", "9")["grades"]}
                if unit == "2":
                    raise (fail_one or RuntimeError(self.FORBIDDEN))
                return self.report(int(unit), {"1": "ABC1001", "3": "ABC1003"}[unit], "8" if unit == "1" else "9")
            return []
        return rj, calls

    def test_a_closed_unit_is_skipped_and_the_rest_still_read(self):
        rj, calls = self.run_cli()
        with patch.object(monitor, "run_json", rj):
            payload = monitor.grade_reports()
        grades = sorted((ctx["unit"], rec["grade"]) for rec, ctx in monitor.walk(payload) if rec.get("name") == "Quiz 1")
        self.assertEqual(grades, [("ABC1001", "8"), ("ABC1003", "9")])
        self.assertEqual(len([c for c in calls if c[:3] == ["moodle", "grades", "list"]]), 4)

    def test_normal_case_is_a_single_call(self):
        rj, calls = self.run_cli(fail_all_units=False)
        with patch.object(monitor, "run_json", rj):
            monitor.grade_reports()
        self.assertEqual(len(calls), 1)

    def test_other_failures_still_fail(self):
        for exc in (monitor.AuthFailure("x"), monitor.TemporaryFailure("x"), RuntimeError("invalid JSON")):
            rj, _ = self.run_cli(fail_one=exc)
            with patch.object(monitor, "run_json", rj), self.assertRaises(type(exc)):
                monitor.grade_reports()

    def test_moodle_check_survives_a_closed_unit(self):
        import tempfile
        from pathlib import Path as _P
        rj, _ = self.run_cli()
        with tempfile.TemporaryDirectory() as d, patch.object(monitor, "run_json", rj):
            st = monitor.State(_P(d) / "s.db")
            cfg = {"keepalive": False, "news": False, "materials": False, "reminder_hours": []}
            monitor.check_moodle(cfg, st, monitor.ZoneInfo("Asia/Kuala_Lumpur"))
            self.assertEqual(len(list(st.db.execute("SELECT 1 FROM items WHERE source='moodle:grades'"))), 2)


if __name__ == "__main__":
    unittest.main()


class Images(unittest.TestCase):
    def test_ed_and_moodle_images_queued_and_sent(self):
        import media
        with tempfile.TemporaryDirectory() as d:
            st = monitor.State(Path(d) / "s.db")
            threads = [{"id": 1, "number": 1, "title": "old", "type": "post", "courseId": 1004}]
            news = {"news": []}
            def rj(cmd, timeout_seconds=120):
                j = " ".join(cmd)
                if j.startswith("edstem units"): return [{"id": 1004, "code": "ABC1004 - Oct", "status": "active"}]
                if "threads list" in j: return threads
                if "threads show" in j: return {"document": "diagram below", "userId": 1, "users": {"1": {"name": "T", "courseRole": "admin"}},
                                                "content": '<document><figure><image src="https://static.au.edusercontent.com/files/AAA"/></figure></document>'}
                if "lessons" in j: return []
                if j.startswith("moodle news"): return news
                if j.startswith("moodle due"): return {"due": []}
                return []
            cfg = monitor.deep_merge(monitor.DEFAULT_CONFIG, {"calendar": {"enabled": False},
                                                               "health": {"enabled": False}, "ontrack": {"enabled": False}, "exams": {"enabled": False}})
            monitor.POST_QUEUE.clear()
            with patch.object(monitor, "run_json", rj):
                monitor.check_ed(cfg["ed"], st, monitor.ZoneInfo("Asia/Kuala_Lumpur"))
                monitor.check_moodle({**cfg["moodle"], "keepalive": False, "grades": False, "materials": False}, st, monitor.ZoneInfo("Asia/Kuala_Lumpur"))
                threads.insert(0, {"id": 2, "number": 9, "title": "Lab sheet", "type": "announcement", "courseId": 1004})
                news["news"].append({"id": 5, "name": "Week 1 diagrams", "unit_code": "ABC1004 - Oct",
                                     "post": {"message_text": "x\n[image] https://learning.monash.edu/p/a.png[image] https://learning.monash.edu/p/b.png"}})
                monitor.check_ed(cfg["ed"], st, monitor.ZoneInfo("Asia/Kuala_Lumpur"))
                lines = monitor.check_moodle({**cfg["moodle"], "keepalive": False, "grades": False, "materials": False}, st, monitor.ZoneInfo("Asia/Kuala_Lumpur"))
            self.assertEqual(lines, [])  # both posts carry images → each goes out as its own album
            self.assertEqual([u for _, us in monitor.POST_QUEUE for u in us], ["https://static.au.edusercontent.com/files/AAA",
                                                                                "https://learning.monash.edu/p/a.png", "https://learning.monash.edu/p/b.png"])
            self.assertNotIn("[图片]", monitor.POST_QUEUE[1][0]); self.assertNotIn("learning.monash.edu/p/", monitor.POST_QUEUE[1][0])
            sent = []
            with patch.object(media, "fetch_image", lambda u: b"png"), \
                 patch.object(monitor, "telegram_send_post", lambda imgs, text: sent.append((len(imgs), text))):
                self.assertEqual(monitor.flush_posts(False), 2)
            self.assertEqual([n for n, _ in sent], [1, 2])  # text + both images in a single message
            self.assertIn("Week 1 diagrams", sent[1][1]); self.assertEqual(monitor.POST_QUEUE, [])

    def test_caption_fits_and_album_shape(self):
        long = '📣 <b>[Moodle ABC1004]</b> 公告：<a href="u">T</a>\n<blockquote expandable><i>Prof</i>\n' + "a&amp;b " * 400 + "</blockquote>"
        cap = monitor.fit_caption(long)
        self.assertLessEqual(monitor._plain_len(cap), 1024)
        self.assertTrue(cap.endswith("</blockquote>")); self.assertIn("<i>Prof</i>", cap); self.assertIn("全文见链接", cap)
        self.assertEqual(monitor.fit_caption("short"), "short")
        calls = []
        def fake_urlopen(req, timeout=0):
            calls.append(req); m = unittest.mock.MagicMock(); m.__enter__.return_value.read.return_value = b'{"ok":true}'; return m
        with patch.dict(monitor.os.environ, {"TELEGRAM_BOT_TOKEN": "x", "TELEGRAM_CHAT_ID": "1"}), \
             patch.object(monitor, "verify_recipient", lambda: None), patch("urllib.request.urlopen", fake_urlopen):
            monitor.telegram_send_post([b"a", b"b"], "hi <b>x</b>")
        self.assertTrue(calls[0].full_url.endswith("/sendMediaGroup"))
        body = calls[0].data.decode(errors="ignore")
        self.assertIn('"media": "attach://p0", "caption": "hi <b>x</b>", "parse_mode": "HTML"', body)
        self.assertIn('name="p1"', body)


class NoFlappingRecovery(unittest.TestCase):
    def test_silenced_ontrack_auth_error_never_triggers_recovered(self):
        import tempfile, json as _json
        from pathlib import Path as _P
        import ontrack
        with tempfile.TemporaryDirectory() as d:
            d = _P(d); cfg = d / "c.json"; db = d / "s.db"
            cfg.write_text(_json.dumps({"ed": {"enabled": False}, "moodle": {"enabled": False}, "calendar": {"enabled": False},
                                        "health": {"enabled": False}, "exams": {"enabled": False}}))
            sent = []
            calls = {"n": 0}
            def flaky(*a, **k):
                calls["n"] += 1
                if calls["n"] % 2:
                    raise ontrack.OnTrackAuthError("refresh_token rejected")
                return []
            with patch.object(ontrack, "check_ontrack", flaky), patch.object(ontrack, "refresh_expiry", lambda: None), \
                 patch.object(monitor, "refresh_calendar", lambda *a: None), \
                 patch.object(monitor, "telegram_send", lambda t: sent.append(t)), \
                 patch.object(monitor, "flush_posts", lambda dry: 0):
                st0 = monitor.State(db); st0.set_flag("online"); st0.commit()
                for _ in range(4):
                    monitor.monitor(cfg, db)
            self.assertFalse(any("恢复正常" in t for t in sent), sent)


class RecoveryNotUndoneByLaterFailure(unittest.TestCase):
    def test_recovered_sent_once_even_if_a_later_check_fails(self):
        import tempfile, json as _json
        from pathlib import Path as _P
        import ontrack, portal
        with tempfile.TemporaryDirectory() as d:
            d = _P(d); cfg = d / "c.json"; db = d / "s.db"
            cfg.write_text(_json.dumps({"ed": {"enabled": False}, "moodle": {"enabled": False}, "calendar": {"enabled": False},
                                        "health": {"enabled": False}}))
            st0 = monitor.State(db); st0.set_flag("online"); st0.set_flag("error:exams"); st0.commit(); st0.db.close()
            sent = []
            def broken_ontrack(*a, **k):
                raise ontrack.OnTrackAuthError("refresh_token rejected")
            with patch.object(portal, "check_exams", lambda *a, **k: []), \
                 patch.object(ontrack, "check_ontrack", broken_ontrack), patch.object(monitor, "refresh_calendar", lambda *a: None), \
                 patch.object(monitor, "telegram_send", lambda t: sent.append(t)), patch.object(monitor, "flush_posts", lambda dry: 0):
                for _ in range(3):
                    monitor.monitor(cfg, db)
            self.assertEqual(sum("Exams 已恢复正常" in t for t in sent), 1, sent)
