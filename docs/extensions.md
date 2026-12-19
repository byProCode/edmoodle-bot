# Extensions

Personal features and settings don't have to be added to this repository. Put a Python file in
`$MONASH_MONITOR_HOME/extensions/` (default `~/monash-monitor/extensions/`) and the bot loads it. There are none by
default, and updating the bot never touches that folder.

**An extension runs with the bot's own access, including your saved logins. Only put code there that you wrote or have read.**

```python
"""extensions/water.py"""
DEFAULTS = {"enabled": True, "glasses": 8}          # config.json can override these under "water"


def briefing(kind, section, state, tz, esc):
    return [f"💧 {section['glasses']} glasses today"] if kind == "daily" else []


def cmd_water(cfg, tz, state):
    return f"💧 {cfg['water']['glasses']} glasses"


COMMANDS = {"water": ("喝水目标", "Water goal", cmd_water)}   # adds /water
```

| Define | When it is used |
|---|---|
| `NAME` | Config section and check name. Default: the file name. It can't be one of the bot's own sections |
| `DEFAULTS` | Defaults for that section. `"enabled": false` turns the hooks below off (commands stay) |
| `check(section, state, tz, run_json, esc, dry_run)` | Every monitor run; returns the lines to push. An error is reported like any other check's |
| `briefing(kind, section, state, tz, esc)` | `"daily"` and `"weekly"` briefings, `/today`, `/week`; returns blocks of text |
| `events(section, state, tz)` | Calendar feed; returns complete `VEVENT` lines |
| `COMMANDS` | `{name: (Chinese, English, handler)}`; `handler(cfg, tz, state)` returns the reply. Built-in commands win |
| `okta_renewed()` | After a new Okta login was saved; returns a result line or nothing |

Text is sent as Telegram HTML: pass anything you didn't write through `esc`. Extensions can import the bot's modules
(`codes`, `digest`, `paths`, …), but only the hooks above are kept stable. Files starting with `_` are skipped. Test one
without sending anything: `scripts/run-once.sh --dry-run --only water` (for extensions with a `check`).
