"""Regression tests for the pre-release review: credentials and redirects, odd inputs, configured sites."""
import _src  # noqa: F401  (puts src/ on sys.path)
import io, json, os, subprocess, tempfile, unittest, urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

import bot, codes, digest, media, monitor

TZ = ZoneInfo("Asia/Kuala_Lumpur")
ROOT = Path(__file__).resolve().parent.parent


class CookieNeverLeavesTheHost(unittest.TestCase):
    def redirect(self, start, target):
        req = urllib.request.Request(start, headers={"Cookie": "MoodleSession=secret", "Authorization": "Bearer x"})
        return media.SameHostRedirect().redirect_request(req, io.BytesIO(), 302, "Found", {}, target)

    def test_off_site_redirect_drops_credentials(self):
        new = self.redirect("https://learning.monash.edu/pluginfile.php/1/a.png", "https://evil.example/a.png")
        self.assertFalse(new.has_header("Cookie")); self.assertFalse(new.has_header("Authorization"))

    def test_downgrade_to_http_drops_credentials(self):
        new = self.redirect("https://learning.monash.edu/a.png", "http://learning.monash.edu/a.png")
        self.assertFalse(new.has_header("Cookie"))

    def test_same_host_keeps_the_cookie(self):
        new = self.redirect("https://learning.monash.edu/a.png", "https://learning.monash.edu/b.png")
        self.assertEqual(new.get_header("Cookie"), "MoodleSession=secret")

    def test_cookie_only_for_the_configured_host(self):
        sent = []
        class Resp(io.BytesIO):
            headers = {"Content-Type": "image/png"}
            def __enter__(self): return self
            def __exit__(self, *a): return False
        def fake_open(req, timeout=0):
            sent.append(req.get_header("Cookie")); return Resp(b"png")
        media._IMAGE_CACHE.clear()
        with patch.object(media._OPENER, "open", fake_open), patch.object(media, "moodle_cookie", lambda: "MoodleSession=s"), \
             patch.object(media, "MOODLE_HOST", "moodle.example.edu"):
            media.fetch_image("https://moodle.example.edu/pluginfile.php/1/a.png")
            media.fetch_image("https://moodle.example.edu.evil.test/a.png")
            media.fetch_image("http://moodle.example.edu/a.png")  # plain http: not fetched at all
        self.assertEqual(sent, ["MoodleSession=s", None])
        media._IMAGE_CACHE.clear()


class OddInputs(unittest.TestCase):
    def test_posts_without_a_unit_code(self):
        news = {"news": [{"id": 3, "name": "Attendance this week", "unit_code": None,
                          "post": {"time_created": 1793245425, "message_text": "Applied 5: D4KP8"}}]}
        with tempfile.TemporaryDirectory() as d:
            st = monitor.State(Path(d) / "s.db")
            with patch.object(codes, "ANNOUNCE_DAYS", 36500):  # the post's fixed date keeps getting older
                got = codes.collect_moodle_codes({"ocr": False}, st, lambda c, timeout_seconds=120: news, TZ)
        self.assertEqual([(c.unit, c.code) for c in got], [("Moodle", "D4KP8")])
        self.assertEqual(codes.unit_label("", "Ed 7"), "Ed 7")
        self.assertEqual(codes.unit_label("abc1001 - Semester 1", "x"), "ABC1001")

    def test_bare_slash_and_failed_reply_do_not_stop_the_bot(self):
        updates = iter([{"result": [{"update_id": 1, "message": {"text": "/", "chat": {"id": 1, "type": "private"}, "from": {"id": 1}}},
                                    {"update_id": 2, "message": {"text": "/nope", "chat": {"id": 1, "type": "private"}, "from": {"id": 1}}}]}])
        def api(method, params=None, timeout=70):
            if method == "getUpdates" and params.get("offset") == -1:
                return {"result": []}
            if method == "getUpdates":
                try:
                    return next(updates)
                except StopIteration:
                    raise KeyboardInterrupt  # end of the test
            return {"ok": True}
        def broken_send(text):
            raise RuntimeError("network down")
        with patch.dict(os.environ, {"TELEGRAM_CHAT_ID": "1"}), patch.object(bot, "api", api), \
             patch.object(monitor, "verify_recipient", lambda: None), patch.object(monitor, "telegram_send", broken_send), \
             patch.object(monitor, "ALLOWED_TELEGRAM_USERNAME", ""), patch("sys.stdout", io.StringIO()), patch("sys.stderr", io.StringIO()):
            with self.assertRaises(KeyboardInterrupt):  # reached the next poll: the loop survived both messages
                bot.main()


class ConfiguredSites(unittest.TestCase):
    def test_links_follow_base_url_and_region(self):
        with tempfile.TemporaryDirectory() as d:
            st = monitor.State(Path(d) / "s.db")
            cfg = monitor.deep_merge(monitor.DEFAULT_CONFIG, {"moodle": {"base_url": "https://moodle.example.edu/"},
                                                              "ed": {"region": "us"}})
            with patch.object(media, "MOODLE_HOST", "learning.monash.edu"):
                monitor.configure_sites(cfg, st)
                self.assertEqual(media.MOODLE_HOST, "moodle.example.edu")
            st.put("moodle:due", "1", {"id": 1, "name": "Q", "type": "quiz", "activity_id": 9, "unit_code": "ABC1001 - x",
                                       "due_at": int((datetime.now(TZ) + timedelta(days=1)).timestamp())})
            st.put("ed:lessons:5", "2", {"id": 2, "title": "L", "dueAt": (datetime.now(TZ) + timedelta(days=1)).isoformat()})
            urls = {d["title"]: d["url"] for d in digest.deadlines(st, TZ)}
        self.assertEqual(urls["Q"], "https://moodle.example.edu/mod/quiz/view.php?id=9")
        self.assertEqual(urls["L"], "https://edstem.org/us/courses/5/lessons/2")


class SetupTelegramParser(unittest.TestCase):
    def test_only_private_chats_and_newest_wins(self):
        script = (ROOT / "scripts/setup-telegram.sh").read_text()
        code = script.split("python3 -c '", 1)[1].split("\n' || true", 1)[0]
        updates = {"result": [
            {"update_id": 1, "message": {"chat": {"id": 11, "type": "private"}, "from": {"username": "old", "first_name": "A"}}},
            {"update_id": 2, "channel_post": {"chat": {"id": -100, "type": "channel"}}},
            {"update_id": 3, "message": {"chat": {"id": -5, "type": "group"}, "from": {"username": "grp"}}},
            {"update_id": 4, "message": {"chat": {"id": 22, "type": "private"}, "from": {"username": "me", "first_name": "B", "last_name": "C"}}}]}
        out = subprocess.run(["python3", "-c", code], input=json.dumps(updates), capture_output=True, text=True, check=True).stdout
        self.assertEqual(out.strip("\n").split("\t"), ["22", "me", "B C"])
        self.assertNotIn("${TOKEN}/getUpdates\"", script)  # the token is not on curl's command line


if __name__ == "__main__":
    unittest.main()
