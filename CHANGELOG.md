# Changelog

All notable changes to this project are listed here. Versions follow [Semantic Versioning](https://semver.org/).

## [Unreleased]

### Added
- Extensions: your own checks, briefing blocks, calendar events and commands can live in
  `~/monash-monitor/extensions/`, outside this repository. See [docs/extensions.md](docs/extensions.md).
- `outage_minutes` (default 30): how long a site may be slow or unreachable before you are told.

### Fixed
- Grades: when Moodle refuses one unit's grade report (e.g. a support site), the other units are still read instead
  of the whole check failing.
- Attendance codes in images: each code is also read on its own, which fixes codes in table rows that wrap onto two
  lines. "Seminar" rows split across lines are recognised. `/code` still says when the two reads disagree.
- A short Ed or Moodle outage no longer sends "check failed" and then "working again" every time. A network error,
  HTTP 5xx or 429 from the CLI is tried once more after 5 seconds (at most 4 retries in 10 minutes), and an
  outage is reported once, only after it has lasted `outage_minutes`. Login problems and other errors are still
  reported at once.

## [1.1.2] — 2026-12-14

### Fixed
- Attendance codes read from images: codes never use I, O, 0 or 1, so a code OCR read with one of them
  (e.g. "JJ" read as "JI") is corrected to the likeliest real code. The push and `/code` show what OCR saw and
  the other likely readings, and the briefings flag the code; codes typed in a post are never changed.
  Codes stored before this fix are corrected when read and are not announced again.
- Open tasks no longer show as finished when you have more than 20: moodle-cli returns 20 rows (5 announcements)
  by default, and a task missing from the list counted as done. The bot now asks for up to 200 tasks and grades
  and 10 announcements. If the task list is still cut off, tasks that were open stay open, and the briefings
  use the last check instead.
- An announcement over 7 days old, or an attendance code in a Moodle post for a class over 14 days ago, is
  stored without a push when it is first seen.
- Telegram connection errors in the log now include the HTTP status (never the URL, which holds the bot token).
- A test with a fixed expiry date (11 Dec 2026) started failing on that day; it now uses a date far ahead.

## [1.1.1] — 2026-12-10

### Fixed
- Server-side sign-in: a "paused" mark from a rejected password no longer survives new credentials that then
  hit a network error, so it can't get stuck paused.
- A corrupt or half-written `portal.json` (or state file) no longer crashes the sign-in; it counts as signed out.
- The student portal is checked at most once an hour, and `--status` no longer contacts it.
- Two full sign-ins never reuse one TOTP code (Okta would reject it and pause the sign-in).
- Okta cookies with a leading-dot domain are accepted; an expiry without a time zone is read as UTC.
- Monitor and sign-in writing the same secret at once can no longer clash on a temp file, and an OnTrack renewal
  no longer overwrites an Okta session that was replaced while it ran.

## [1.1.0] — 2026-12-10

### Added
- **Optional server-side sign-in** (`src/okta_autologin.py`, `scripts/okta-auth-setup.sh`,
  `monash-okta-autologin.timer`): with your Okta username, password and TOTP secret stored on the server,
  it signs in to Okta and Moodle by itself with [okta-auth](https://github.com/bunizao/okta-auth), renews
  OnTrack, and renews a signed-out Moodle or student portal from the live Okta session. Off unless you set it up;
  stops after a rejected password or code so the account is never locked.
- The student portal can sign in again from a live Okta session (`portal.renew_from_okta`).

## [1.0.1] — 2026-12-03

### Fixed
- Pushes are no longer lost when Telegram is unreachable: undelivered messages wait in an outbox and go out
  first on the next run. Albums and files leave the queue only once they are delivered.
- A check that fails halfway no longer leaves its albums queued, so they are not sent twice.
- Long messages are split instead of cut off, including weekly briefings over Telegram's 4096-character limit.
- Two grade items with the same name in one unit no longer overwrite each other and re-notify every run.
- `/remind` saves to `remind.json` next to the database, so it no longer fails with "database is locked"
  while a check is running.
- Loading the config no longer changes the built-in defaults.
- OnTrack target-date reminders fire at every threshold (e.g. 72 h and 24 h), not only the first.
- Exam countdowns count calendar days: an exam tomorrow morning shows "in 1 day", not "today".
- Attendance-code reminders: an old post edited weeks later no longer re-announces last week's code.
  A code already seen for a class is never announced again, a day of month is only placed up to 7 days
  ahead of the post, and a row whose day can't be placed is skipped instead of treated as undated.

## [1.0.0] — 2026-11-30

First public release.

### Added
- **Pushes to Telegram**: new Ed threads, announcements and lessons; Moodle tasks, deadline reminders
  (with the real submission status), announcements, grades, materials, recordings and files.
- **Grades**: per-unit marks from weighted Moodle items, what you need to pass, a first-year WAM estimate.
- **OnTrack**: status changes, tutor comments, target-date reminders; login renews itself from a saved Okta session.
- **Exams**: the student-portal exam timetable, changes, reminders and a countdown.
- **Attendance-code reminders**: codes posted by staff on Ed and Moodle (text or images via OCR). Reminder only:
  nothing ever reads or submits to an attendance site.
- **Commands**: `/today`, `/week`, `/due`, `/code`, `/grades`, `/exams`, `/ontrack`, `/remind`, `/okta`, `/status`, `/help`.
- **Daily and weekly briefings**, an optional iCalendar feed, server-health alerts.
- **Languages**: every message in English or Simplified Chinese (`"language"` in the config).
- **Optional login renewal** (macOS + Chrome): extension → local agent → SSH forced command on the server,
  in English and Simplified Chinese.
- systemd units, setup scripts, CI on Python 3.11–3.13, 105 tests.

### Security
- Read-only by design: mutating CLI verbs are refused, OnTrack and the portal are read through fixed GET paths.
- The bot only sends to and answers one private chat (chat id, sender id, optional username lock).
- The Moodle session cookie is never sent to another host, including across redirects.

[Unreleased]: https://github.com/byProCode/edmoodle-bot/compare/v1.1.2...HEAD
[1.1.2]: https://github.com/byProCode/edmoodle-bot/compare/v1.1.1...v1.1.2
[1.1.1]: https://github.com/byProCode/edmoodle-bot/compare/v1.1.0...v1.1.1
[1.1.0]: https://github.com/byProCode/edmoodle-bot/compare/v1.0.1...v1.1.0
[1.0.1]: https://github.com/byProCode/edmoodle-bot/compare/v1.0.0...v1.0.1
[1.0.0]: https://github.com/byProCode/edmoodle-bot/releases/tag/v1.0.0
