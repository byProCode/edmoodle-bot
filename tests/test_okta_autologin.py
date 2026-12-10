"""okta_autologin: the optional server-side Monash sign-in (okta-auth is faked: no network, no real login)."""
from __future__ import annotations
import _src  # noqa: F401  (puts src/ on sys.path)
import os, sys, tempfile, time, types, unittest
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import io, json, re
import i18n, ontrack, portal, renew_recv


@dataclass
class Cookie:
    name: str
    value: str
    domain: str
    path: str = "/"
    expires: int | None = None


@dataclass
class Result:
    cookies: list
    device_token: str | None
    landing_url: str = "https://learning.monash.edu/"
    okta_session: list = field(default_factory=list)
    idp_host: str | None = "monashuni.okta.com"


class SignInError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code, self.message, self.device_token = code, "x", None


fake = types.ModuleType("okta_auth")
fake.Cookie, fake.OktaSignInError = Cookie, SignInError
sys.modules["okta_auth"] = fake
import okta_autologin as oa  # noqa: E402

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)


class Plan(unittest.TestCase):
    def test_plan(self):
        self.assertEqual(oa.plan(NOW, None, True), "full")
        self.assertEqual(oa.plan(NOW, NOW + timedelta(minutes=60), True), "full")  # about to end
        self.assertEqual(oa.plan(NOW, NOW + timedelta(hours=5), False), "moodle")  # no MFA needed
        self.assertEqual(oa.plan(NOW, NOW + timedelta(hours=5), True), "none")


class Run(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        self.creds = d / "okta-auth.env"
        self.creds.write_text("OKTA_USERNAME=student@example.edu\nOKTA_PASSWORD=pw=x\nOKTA_TOTP_SECRET=jbsw y3dp\n")
        os.chmod(self.creds, 0o600)
        self.okta_file = d / "okta.cookie"
        self.calls, self.sent, self.pasted = [], [], []
        self.okta_alive, self.moodle_ok, self.error = False, False, None
        self.portal_ok, self.portal_renewed, self.portal_error = True, [], None
        self.patches = [
            patch.object(oa, "CREDS", self.creds), patch.object(oa, "DEVICE_TOKEN", d / "dt"),
            patch.object(oa, "STATE", d / "state.json"), patch.object(oa, "LOCK", d / "lock"),
            patch.object(renew_recv, "_config", lambda: {}),
            patch.object(ontrack, "OKTA_COOKIE", self.okta_file), patch.object(renew_recv, "LOG", d / "renew.log"),
            patch.object(renew_recv, "notify", self.sent.append),
            patch.object(ontrack, "okta_session", self.fake_session),
            patch.object(ontrack, "renew_from_okta", lambda: True),
            patch.object(ontrack, "access_token", lambda force=False: "t"),
            patch.object(ontrack, "api_get", lambda p: []),
            patch.object(renew_recv, "moodle_cli", self.fake_moodle),
            patch.object(fake, "sign_in", self.fake_sign_in, create=True),
            patch.object(portal, "credentials", lambda: {"apiKey": "k", "refreshToken": "r", "uid": "u"}),
            patch.object(portal, "fetch_events", self.fake_events),
            patch.object(portal, "renew_from_okta", self.fake_portal_renew),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def fake_session(self, header):
        if "sid=NEW" in header or (self.okta_alive and header):
            return {"status": "ACTIVE", "expiresAt": "2026-12-11T00:00:00.000Z"}
        return None

    def fake_moodle(self, args, stdin=None):
        if args[:2] == ["auth", "login"]:
            self.pasted.append(stdin)
            self.moodle_ok = True
            return 0, {}
        return 0, {"session_alive": self.moodle_ok}

    def fake_events(self, cred=None):
        if not self.portal_ok:
            raise portal.PortalAuthError("expired")
        return {}

    def fake_portal_renew(self, header):
        self.portal_renewed.append(header)
        if self.portal_error:
            raise self.portal_error
        self.portal_ok = True
        return {}

    async def fake_sign_in(self, **kw):
        self.calls.append(kw)
        if self.error:
            raise SignInError(self.error)
        return Result(cookies=[Cookie("MoodleSessionlearning", "abc123", "learning.monash.edu")],
                      device_token="DT1",
                      okta_session=[Cookie("sid", "NEW", "monashuni.okta.com"), Cookie("idx", "I", "monashuni.okta.com"),
                                    Cookie("other", "z", "cdn.example.com")])

    def test_full_sign_in_installs_everything(self):
        self.assertEqual(oa.run(), 0)
        [kw] = self.calls
        self.assertEqual(kw["password"], "pw=x")  # split on the first "=" only
        self.assertEqual(kw["totp_secret"], "JBSWY3DP")
        self.assertNotIn("okta_session", kw)
        self.assertEqual(self.okta_file.read_text().strip(), "sid=NEW; idx=I")  # only Okta's own cookies
        self.assertEqual(oct(self.okta_file.stat().st_mode & 0o777), "0o600")
        self.assertEqual(self.pasted, ["MoodleSessionlearning=abc123\n"])
        self.assertEqual((Path(self.tmp.name) / "dt").read_text().strip(), "DT1")
        self.assertEqual(len(self.sent), 1)
        self.assertIn("服务器已能自己登录", self.sent[0])
        self.assertNotIn("pw=x", self.sent[0] + (Path(self.tmp.name) / "renew.log").read_text())
        self.assertEqual(oa.run(), 0)  # second run: everything alive, nothing to do
        self.assertEqual(len(self.calls), 1)

    def test_moodle_only_uses_the_live_okta_session(self):
        self.okta_file.write_text("sid=OLD; idx=I\n")
        self.okta_alive = True
        self.assertEqual(oa.run(), 0)
        [kw] = self.calls
        self.assertNotIn("password", kw)  # no password, no code
        self.assertEqual([(c.name, c.value) for c in kw["okta_session"]], [("sid", "OLD"), ("idx", "I")])
        self.assertEqual(self.okta_file.read_text().strip(), "sid=OLD; idx=I")  # Okta untouched

    def test_rejected_password_stops_until_credentials_change(self):
        self.error = "credentials_rejected"
        self.assertEqual(oa.run(), 1)
        self.assertIn("已暂停", self.sent[-1])
        self.error = None
        oa.run()
        oa.run()
        self.assertEqual(len(self.calls), 1)  # never retried with the same credentials
        os.utime(self.creds, (time.time() + 5, time.time() + 5))
        self.assertEqual(oa.run(), 0)
        self.assertEqual(len(self.calls), 2)

    def test_network_failure_backs_off_without_stopping(self):
        self.error = "network"
        self.assertEqual(oa.run(), 1)
        oa.run()
        self.assertEqual(len(self.calls), 1)  # waits an hour
        st = oa.load_state()
        self.assertNotIn("stopped", st)
        st["failed_at"] -= 3700
        oa.save_state(st)
        self.error = None
        self.assertEqual(oa.run(), 0)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(sum("一小时后再试" in s for s in self.sent), 1)

    def test_signed_out_portal_renewed_from_live_okta(self):
        self.okta_file.write_text("sid=OLD; idx=I\n")
        self.okta_alive = self.moodle_ok = True
        self.portal_ok = False
        self.assertEqual(oa.run(), 0)
        self.assertEqual(self.calls, [])  # no password, no code
        self.assertEqual(self.portal_renewed, ["sid=OLD; idx=I"])
        self.assertEqual(oa.run(), 0)  # alive now: left alone
        self.assertEqual(len(self.portal_renewed), 1)

    def test_full_sign_in_also_renews_portal_with_the_new_session(self):
        self.portal_ok = False
        self.assertEqual(oa.run(), 0)
        self.assertEqual(self.portal_renewed, ["sid=NEW; idx=I"])
        self.assertIn("学生门户 ✓", self.sent[0])

    def test_portal_failure_backs_off_and_notifies_once(self):
        self.okta_file.write_text("sid=OLD; idx=I\n")
        self.okta_alive = self.moodle_ok = True
        self.portal_ok, self.portal_error = False, portal.PortalAuthError("no")
        oa.run()
        oa.run()
        self.assertEqual(len(self.portal_renewed), 1)  # waits an hour
        st = oa.load_state()
        st["portal_failed_at"] -= 3700
        oa.save_state(st)
        oa.run()
        self.assertEqual(len(self.portal_renewed), 2)
        self.assertEqual(sum("学生门户" in m for m in self.sent), 1)
        self.portal_error = None
        st = oa.load_state()
        st["portal_failed_at"] -= 3700
        oa.save_state(st)
        oa.run()
        self.assertNotIn("portal_error", oa.load_state())

    def test_portal_left_alone_without_okta(self):
        self.moodle_ok, self.portal_ok = True, False
        self.creds.unlink()
        self.assertEqual(oa.run(), 0)
        self.assertEqual(self.portal_renewed, [])

    def test_english_notices_and_moodle_site_from_config(self):
        i18n.set_language("en")
        try:
            with patch.object(renew_recv, "_config", lambda: {"moodle": {"base_url": "https://moodle.example.edu/"}}):
                self.assertEqual(oa.run(), 0)
            self.assertEqual(self.calls[0]["url"], "https://moodle.example.edu/login/index.php")
            self.assertIn("can now sign in to Monash by itself", self.sent[0])
            self.assertIsNone(re.search(r"[一-鿿]", self.sent[0]))
            self.error = "passcode_rejected"
            self.okta_file.unlink()
            os.utime(self.creds, (time.time() + 5, time.time() + 5))
            self.assertEqual(oa.run(), 1)
            self.assertIn("paused", self.sent[-1])
            self.assertIsNone(re.search(r"[一-鿿]", self.sent[-1]))
        finally:
            i18n.set_language("zh-CN")

    def test_no_credentials_file_does_nothing(self):
        self.creds.unlink()
        self.assertEqual(oa.run(), 0)
        self.assertEqual((self.calls, self.sent, self.pasted), ([], [], []))

    def test_loose_file_mode_is_refused(self):
        os.chmod(self.creds, 0o644)
        self.assertEqual(oa.run(), 1)
        self.assertEqual(self.calls, [])


class FakeResp(io.BytesIO):
    def __init__(self, url, body=b""):
        super().__init__(body)
        self.url, self.status, self.headers = url, 200, {}

    def geturl(self):
        return self.url

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class PortalFromOkta(unittest.TestCase):
    """portal.renew_from_okta walks the portal's own SSO flow; every HTTP call is faked."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.reqs, self.saved = [], []
        self.callback = "https://home.student.monash/authorization_code/callback?code=C1&state=S1"
        self.p = [patch.object(portal, "CRED_FILE", Path(self.tmp.name) / "portal.json"),
                  patch.object(portal.urllib.request, "urlopen", self.google)]
        for x in self.p:
            x.start()

    def tearDown(self):
        for x in self.p:
            x.stop()
        self.tmp.cleanup()

    def opener(self, landed, token_status=200):
        test = self

        class O:
            def open(self, req, timeout=30):
                test.reqs.append(req)
                if "/sso/authorization_code/login" in req.full_url:
                    return FakeResp(landed)
                if token_status != 200:
                    raise portal.urllib.error.HTTPError(req.full_url, token_status, "x", {}, io.BytesIO(b"{}"))
                return FakeResp(req.full_url, json.dumps({"firebase_custom_token": "CT"}).encode())
        return O()

    def google(self, req, timeout=30):
        self.reqs.append(req)
        assert json.loads(req.data) == {"token": "CT", "returnSecureToken": True}
        import base64  # Google's real reply has no localId: the uid is in the ID token
        claims = base64.urlsafe_b64encode(json.dumps({"user_id": "U1"}).encode()).decode().rstrip("=")
        return FakeResp(req.full_url, json.dumps({"idToken": f"h.{claims}.s", "refreshToken": "RT2",
                                                  "expiresIn": "3600", "isNewUser": False}).encode())

    def test_happy_path_saves_new_login(self):
        cred = portal.renew_from_okta("sid=X", opener=self.opener(self.callback))
        self.assertEqual(cred, {"apiKey": portal.WEB_API_KEY, "refreshToken": "RT2", "uid": "U1"})
        self.assertEqual(portal.credentials(), cred)
        tok = self.reqs[1].full_url
        self.assertIn("code=C1", tok)
        self.assertIn("state=S1", tok)
        self.assertEqual(oct(portal.CRED_FILE.stat().st_mode & 0o777), "0o600")

    def test_okta_signed_out_lands_on_login_page(self):
        with self.assertRaises(portal.PortalAuthError):
            portal.renew_from_okta("sid=X", opener=self.opener("https://monashuni.okta.com/signin"))
        self.assertFalse(portal.CRED_FILE.exists())

    def test_access_denied(self):
        with self.assertRaises(portal.PortalAuthError):
            portal.renew_from_okta("sid=X", opener=self.opener(self.callback, token_status=403))

    def test_other_account_refused(self):
        portal._save({"apiKey": "k", "refreshToken": "old", "uid": "SOMEONE"})
        with self.assertRaises(portal.PortalAuthError):
            portal.renew_from_okta("sid=X", opener=self.opener(self.callback))
        self.assertEqual(portal.credentials()["refreshToken"], "old")


if __name__ == "__main__":
    unittest.main()
