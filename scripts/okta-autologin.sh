#!/usr/bin/env bash
# Optional: the server's own Monash sign-in (src/okta_autologin.py) with the monitor's environment, so
# moodle-cli is on PATH and Telegram notices work. Runs okta-auth from its own venv (venv-okta).
# Does nothing until scripts/okta-auth-setup.sh has saved your login.
set -euo pipefail
ROOT="${MONASH_MONITOR_HOME:-$HOME/monash-monitor}"
. "$ROOT/app/scripts/env.sh"
[ -f "$ROOT/secrets/telegram.env" ] && { set -a; . "$ROOT/secrets/telegram.env"; set +a; }
exec "$ROOT/venv-okta/bin/python" "$ROOT/app/src/okta_autologin.py" "$@"
