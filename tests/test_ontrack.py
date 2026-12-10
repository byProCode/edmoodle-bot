import _src  # noqa: F401  (puts src/ on sys.path)
import tempfile, unittest, unittest.mock
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo
import monitor, ontrack, digest

TZ = ZoneInfo("Asia/Kuala_Lumpur")


def fake_get(status="ready_for_feedback", comments=0, target=None):
    target = target or (datetime.now(TZ).date() + timedelta(days=2)).isoformat()
    data = {
        "projects": [{"id": 8652, "unit": {"id": 31, "code": "ABC1001", "my_role": "Student", "active": True}, "target_grade": 3}],
        "projects/8652": {"unit_id": 31, "target_grade": 3, "tasks": [
            {"task_definition_id": 392, "status": status, "due_date": "2026-11-22", "num_new_comments": comments}]},
        "units/31": {"task_definitions": [
            {"id": 392, "abbreviation": "P1", "name": "Getting Started", "target_grade": 0, "target_date": "2026-11-01", "due_date": "2026-11-22", "target_due_date": None},
            {"id": 407, "abbreviation": "P2", "name": "Sequence and Data", "target_grade": 0, "target_date": target, "due_date": "2026-11-22", "target_due_date": None}]},
    }
    return lambda path: data[path]


class Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = monitor.State(Path(self.tmp.name) / "s.db")

    def tearDown(self):
        self.tmp.cleanup()

    def run_check(self, get):
        return ontrack.check_ontrack({"reminder_hours": [72, 24]}, self.state, TZ, monitor.esc, get)

    def test_baseline_then_changes(self):
        self.assertEqual(self.run_check(fake_get()), [])  # baseline: silent
        lines = self.run_check(fake_get(status="complete", comments=2))
        text = "\n".join(lines)
        self.assertIn("待反馈 → <b>已完成</b>", text)
        self.assertIn("<b>2</b> 条新评论", text)
        self.assertIn("P2 Sequence and Data", text)  # not started, target in 2 days → reminder
        self.assertNotIn("⏰", "\n".join(self.run_check(fake_get(status="complete", comments=2))))  # once only

    def test_deadlines_and_summary(self):
        self.run_check(fake_get())
        items = [d for d in digest.deadlines(self.state, TZ) if d["kind"] == "ontrack"]
        self.assertEqual({d["title"].split()[0]: d["done"] for d in items}, {"P1": True, "P2": False})
        s = ontrack.summary(self.state, monitor.esc, datetime.now(TZ).date())
        self.assertIn("OnTrack ABC1001", s)
        self.assertIn("P2 Sequence and Data", s)

    def test_only_get_on_allowed_paths(self):
        with self.assertRaises(ValueError):
            ontrack.api_get("projects/1/task_def_id/2/comments")
        with patch.object(ontrack, "access_token", return_value={"username": "u", "token": "t", "expiry": 0}), \
             patch("urllib.request.urlopen") as op:
            op.return_value.__enter__.return_value.read.return_value = b"[]"
            ontrack.api_get("projects")
            req = op.call_args[0][0]
            self.assertEqual(req.get_method(), "GET")
            self.assertTrue(req.full_url.startswith("https://ontrack.infotech.monash.edu/api/"))


class Relogin(unittest.TestCase):
    def test_warns_once_before_refresh_expiry(self):
        with tempfile.TemporaryDirectory() as d:
            state = monitor.State(Path(d) / "s.db")
            exp = Path(d) / "exp"
            exp.write_text((datetime.now(ZoneInfo("UTC")) + timedelta(hours=5)).isoformat())
            with patch.object(ontrack, "EXPIRY_FILE", exp), patch.object(ontrack, "credentials", return_value={"x": 1}), \
                 patch.object(ontrack, "snapshot", return_value=[]), patch.object(ontrack, "OKTA_COOKIE", Path(d) / "none"):
                first = ontrack.check_ontrack({}, state, TZ, monitor.esc)
                second = ontrack.check_ontrack({}, state, TZ, monitor.esc)
            self.assertTrue(any("登录将于" in l for l in first))
            self.assertEqual(second, [])

    def test_no_warning_when_okta_can_renew(self):
        with tempfile.TemporaryDirectory() as d:
            state = monitor.State(Path(d) / "s.db")
            exp, okta = Path(d) / "exp", Path(d) / "okta.cookie"
            exp.write_text((datetime.now(ZoneInfo("UTC")) + timedelta(hours=5)).isoformat())
            okta.write_text("sid=abc")
            with patch.object(ontrack, "EXPIRY_FILE", exp), patch.object(ontrack, "credentials", return_value={"x": 1}), \
                 patch.object(ontrack, "snapshot", return_value=[]), patch.object(ontrack, "OKTA_COOKIE", okta):
                self.assertEqual(ontrack.check_ontrack({}, state, TZ, monitor.esc), [])


class Exchange(unittest.TestCase):
    def test_exchange_caches_and_stores_rotated_refresh(self):
        with tempfile.TemporaryDirectory() as d:
            cred, acc = Path(d) / "ontrack.env", Path(d) / "access.json"
            cred.write_text("ONTRACK_USERNAME=u\nONTRACK_REFRESH=old\n")
            resp = unittest.mock.MagicMock()
            resp.read.return_value = b'{"auth_token":"AT","auth_token_expiry":"2099-01-01T00:00:00Z","user":{"username":"u"}}'
            resp.headers.get_all.return_value = ["refresh_token=new; path=/api/auth; HttpOnly"]
            with patch.object(ontrack, "CRED_FILE", cred), patch.object(ontrack, "ACCESS_FILE", acc), \
                 patch("urllib.request.urlopen") as op:
                op.return_value.__enter__.return_value = resp
                a = ontrack.access_token()
                req = op.call_args[0][0]
                self.assertEqual(req.get_method(), "POST")
                self.assertTrue(req.full_url.endswith("/api/auth/access-token"))
                self.assertIn("refresh_token=old", req.get_header("Cookie"))
                self.assertEqual(a["token"], "AT")
                self.assertIn("ONTRACK_REFRESH=new", cred.read_text())
                ontrack.access_token()  # cached: no second exchange
                self.assertEqual(op.call_count, 1)


class NullReply(unittest.TestCase):
    def test_null_exchange_reply_is_auth_error(self):
        with tempfile.TemporaryDirectory() as d:
            cred, acc = Path(d) / "ontrack.env", Path(d) / "access.json"
            cred.write_text("ONTRACK_USERNAME=u\nONTRACK_REFRESH=old\n")
            resp = unittest.mock.MagicMock()
            resp.read.return_value = b"null"
            resp.headers.get_all.return_value = []
            with patch.object(ontrack, "CRED_FILE", cred), patch.object(ontrack, "ACCESS_FILE", acc), \
                 patch.object(ontrack, "OKTA_COOKIE", Path(d) / "none"), patch("urllib.request.urlopen") as op:
                op.return_value.__enter__.return_value = resp
                with self.assertRaises(ontrack.OnTrackAuthError):
                    ontrack.access_token()


OKTA_SSO = "https://monashuni.okta.com/app/x/sso/saml?SAMLRequest=abc"
ACS = "https://ontrack.infotech.monash.edu/api/auth/jwt"


class FakeOpener:
    """Plays OnTrack + Okta for renew_from_okta: method → Okta auto-post form → ACS sets the cookie."""

    def __init__(self, jar, form_action=ACS, signed_in=True):
        self.jar, self.form_action, self.signed_in, self.calls = jar, form_action, signed_in, []

    def open(self, req, timeout=None):
        url = req.full_url
        self.calls.append((req.get_method(), url, req.data))
        if url.endswith("/api/auth/method"):
            body = '{"method":"saml","redirect_to":"%s"}' % OKTA_SSO
        elif url == OKTA_SSO:
            body = ('<form method="post" action="%s"><input type="hidden" name="SAMLResponse" value="RESP&#x3d;"/>'
                    '<input type="hidden" name="RelayState" value="rs"/></form>' % self.form_action) if self.signed_in \
                else '<form action="/login"><input name="username"/></form>'
        elif url == ACS:
            url, body = "https://ontrack.infotech.monash.edu/sign_in?authToken=tmp1&username=abcd0001", "spa"
        else:
            assert url.endswith("/api/auth") and req.get_method() == "POST"
            for name, value in (("refresh_token", "fresh-token"), ("username", "abcd0001")):
                self.jar.set_cookie(ontrack.http.cookiejar.Cookie(
                    0, name, value, None, False, "ontrack.infotech.monash.edu", False, False, "/", True, True,
                    4102444800 if name == "refresh_token" else None, False, None, None, {}))
            body = "ok"
        resp = unittest.mock.MagicMock()
        resp.geturl.return_value = url
        resp.read.return_value = body.encode()
        resp.__enter__.return_value = resp
        return resp


class OktaRenew(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        self.cred, self.acc, self.exp, self.okta = d / "ontrack.env", d / "access.json", d / "exp", d / "okta.cookie"
        self.cred.write_text("ONTRACK_USERNAME=abcd0001\nONTRACK_REFRESH=dead\n")
        self.acc.write_text("{}")
        self.okta.write_text("sid=abc; idx=def")
        self.patches = [patch.object(ontrack, "CRED_FILE", self.cred), patch.object(ontrack, "ACCESS_FILE", self.acc),
                        patch.object(ontrack, "EXPIRY_FILE", self.exp), patch.object(ontrack, "OKTA_COOKIE", self.okta),
                        patch.object(ontrack, "_last_renew", 0.0)]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def renew(self, **kw):
        jar = ontrack.http.cookiejar.CookieJar()
        op = FakeOpener(jar, **kw)
        return op, ontrack.renew_from_okta(opener=op, jar=jar)

    def test_renew_stores_new_refresh_token(self):
        op, ok = self.renew()
        self.assertTrue(ok)
        self.assertEqual(self.cred.read_text(), "ONTRACK_USERNAME=abcd0001\nONTRACK_REFRESH=fresh-token\n")
        self.assertFalse(self.acc.exists())  # stale access token dropped
        self.assertTrue(self.exp.read_text().startswith("2100-01-01"))
        method, url, data = op.calls[-2]
        self.assertEqual((method, url), ("POST", ACS))
        self.assertIn(b"SAMLResponse=RESP%3D", data)  # html entities decoded, then form-encoded
        method, url, data = op.calls[-1]  # one-time token traded for a remembered login
        self.assertEqual((method, url), ("POST", "https://ontrack.infotech.monash.edu/api/auth"))
        self.assertEqual(ontrack.json.loads(data), {"username": "abcd0001", "auth_token": "tmp1", "remember": True})
        self.assertEqual(oct(self.cred.stat().st_mode & 0o777), "0o600")

    def test_saml_answer_is_only_posted_to_ontrack(self):
        with self.assertRaises(ontrack.OnTrackAuthError):
            self.renew(form_action="https://evil.example/acs")
        self.assertIn("ONTRACK_REFRESH=dead", self.cred.read_text())

    def test_okta_signed_out_is_auth_error(self):
        with self.assertRaises(ontrack.OnTrackAuthError):
            self.renew(signed_in=False)

    def test_access_token_renews_once_when_refresh_rejected(self):
        good = {"token": "AT", "expiry": 9e9, "username": "abcd0001"}
        self.acc.unlink()
        with patch.object(ontrack, "_exchange", side_effect=[ontrack.OnTrackAuthError("rejected"), good]) as ex, \
             patch.object(ontrack, "renew_from_okta", return_value=True) as rn:
            self.assertEqual(ontrack.access_token(), good)
            self.assertEqual((ex.call_count, rn.call_count), (2, 1))
        with patch.object(ontrack, "_exchange", side_effect=ontrack.OnTrackAuthError("rejected")), \
             patch.object(ontrack, "renew_from_okta") as rn:
            with self.assertRaises(ontrack.OnTrackAuthError):
                ontrack.access_token()  # tried moments ago: no Okta loop
            rn.assert_not_called()

    def file_renew(self, op):
        """renew_from_okta reading okta.cookie itself (no jar passed in), sharing its jar with the fake."""
        with patch.object(ontrack, "okta_jar", lambda h, real=ontrack.okta_jar: op.jar.__dict__.update(
                real(h).__dict__) or op.jar):
            return ontrack.renew_from_okta(opener=op)

    def test_okta_session_replaced_meanwhile_is_not_overwritten(self):
        op = FakeOpener(ontrack.http.cookiejar.CookieJar())
        real_open = op.open

        def open_(req, timeout=None):
            if req.full_url == ACS:  # autologin installs a fresh Okta session mid-renewal
                self.okta.write_text("sid=FRESH; idx=new")
            return real_open(req, timeout)
        op.open = open_
        self.assertTrue(self.file_renew(op))
        self.assertEqual(self.okta.read_text(), "sid=FRESH; idx=new")

    def test_okta_session_written_back_when_unchanged(self):
        self.okta.write_text("sid=abc;idx=def")  # written back normalised
        op = FakeOpener(ontrack.http.cookiejar.CookieJar())
        self.assertTrue(self.file_renew(op))
        self.assertEqual(sorted(self.okta.read_text().split("; ")), ["idx=def", "sid=abc"])


if __name__ == "__main__":
    unittest.main()
