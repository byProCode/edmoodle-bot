"""Extensions: own code kept outside the repository (src/extensions.py)."""
import _src  # noqa: F401  (puts src/ on sys.path)
import json, os, sys, tempfile, unittest
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo
import digest, extensions, monitor, paths
from test_monitor import Fake

os.environ.setdefault("TELEGRAM_CHAT_ID", "123456789")
import bot

TZ = ZoneInfo("Asia/Kuala_Lumpur")
NOTES = '''
DEFAULTS = {"enabled": True, "word": "hello"}
def _cmd(cfg, tz, state):
    return "note: " + cfg["notes"]["word"]
COMMANDS = {"notes": ("我的笔记", "My notes", _cmd), "due": ("x", "x", _cmd)}
def check(section, state, tz, run_json, esc, dry_run):
    if section["word"] == "boom":
        raise ValueError("bad note")
    return ["CHECKED " + section["word"]]
def briefing(kind, section, state, tz, esc):
    return [f"BLOCK {kind} {section['word']}", ""]
def events(section, state, tz):
    return ["BEGIN:VEVENT", "UID:note-1", "END:VEVENT"]
def okta_renewed():
    return "notes ok"
'''
QUIET = {"codes": {"enabled": False}, "health": {"enabled": False}, "ontrack": {"enabled": False}, "exams": {"enabled": False}}


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        for p in (patch.object(paths, "EXTENSIONS", self.dir / "extensions"), patch.object(extensions, "_loaded", None)):
            p.start()
            self.addCleanup(p.stop)

    def add(self, name, text):
        paths.EXTENSIONS.mkdir(exist_ok=True)
        (paths.EXTENSIONS / name).write_text(text, encoding="utf-8")
        extensions._loaded = None

    def config(self, **more):
        path = self.dir / "c.json"
        path.write_text(json.dumps({**QUIET, **more}))
        return path

    def run_monitor(self, **more):
        sent = []
        with patch.object(monitor, "run_json", Fake()), patch.object(monitor, "telegram_send", sent.append):
            code = monitor.monitor(self.config(**more), self.dir / "s.db")
        return code, "\n".join(sent)


class None_(Base):
    def test_no_folder_changes_nothing(self):
        self.assertEqual(extensions.load(), [])
        self.assertEqual(set(monitor.load_config(self.config())), set(monitor.DEFAULT_CONFIG))
        self.assertNotIn("扩展", bot.cmd_help(None, TZ, None))


class OneExtension(Base):
    def setUp(self):
        super().setUp()
        self.add("notes.py", NOTES)

    def test_check_runs_with_its_own_section(self):
        self.assertIn("CHECKED hello", self.run_monitor()[1])
        self.assertIn("CHECKED bye", self.run_monitor(notes={"word": "bye"})[1])

    def test_can_be_turned_off(self):
        _, text = self.run_monitor(notes={"enabled": False})
        self.assertNotIn("CHECKED", text)
        self.assertEqual(extensions.briefing("daily", {"notes": {"enabled": False}}, None, TZ, monitor.esc), [])

    def test_a_failing_check_is_reported_and_the_rest_still_runs(self):
        code, text = self.run_monitor(notes={"word": "boom"})
        self.assertEqual(code, 1)
        self.assertIn("bad note", text)
        self.assertIn("已上线", text)

    def test_briefing_calendar_and_okta(self):
        st = monitor.State(self.dir / "b.db")
        cfg = monitor.load_config(self.config())
        text = digest.briefing("daily", st, TZ, monitor.esc, extra=extensions.briefing("daily", cfg, st, TZ, monitor.esc))
        self.assertIn("BLOCK daily hello", text.split("\n\n")[1])
        ics = digest.build_ics(st, TZ, extensions.events(cfg, st, TZ))
        self.assertIn("UID:note-1", ics)
        self.assertEqual(ics.count("BEGIN:VEVENT"), ics.count("END:VEVENT"))
        self.assertEqual(extensions.okta_renewed(), ["notes ok"])

    def test_commands(self):
        self.assertIn(("notes", "我的笔记"), bot.commands())
        self.assertEqual([c for c, _ in bot.commands()].count("due"), 1)  # a built-in command is never replaced
        self.assertIn("/notes", bot.cmd_help(None, TZ, None))
        handler = extensions.commands()["notes"][-1]
        self.assertEqual(handler(monitor.load_config(self.config()), TZ, None), "note: hello")


class BadExtensions(Base):
    def test_broken_hidden_and_clashing_files_are_skipped(self):
        self.add("broken.py", "import does_not_exist_at_all")
        self.add("_helper.py", "raise SystemExit")
        self.add("twice.py", "NAME = 'good'")
        self.add("good.py", "NAME = 'good'\ndef briefing(*a): raise RuntimeError('x')\ndef okta_renewed(): raise RuntimeError('x')")
        self.add("clash.py", "NAME = 'moodle'\ndef check(*a, **k): raise SystemExit")
        self.assertEqual([m.NAME for m in extensions.active(monitor.DEFAULT_CONFIG)], ["good"])
        self.assertTrue(monitor.load_config(self.config())["moodle"]["base_url"])
        self.assertEqual(extensions.briefing("daily", {}, None, TZ, monitor.esc), [])
        self.assertEqual(extensions.okta_renewed(), ["good ✗ RuntimeError"])
        self.assertEqual(self.run_monitor()[0], 0)


if __name__ == "__main__":
    unittest.main()
