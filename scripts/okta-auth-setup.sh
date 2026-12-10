#!/usr/bin/env bash
# Optional: let the server sign in to Monash by itself (see README, "Server signs in by itself").
# Installs okta-auth into its own venv, saves your Okta username, password and TOTP secret to
# secrets/okta-auth.env (mode 600), then tries one sign-in.
# Anyone who can read that file can sign in as you: only use this on a server you alone control.
# Typed values are not echoed, not put in shell history, and never passed as command arguments.
set -euo pipefail
ROOT="${MONASH_MONITOR_HOME:-$HOME/monash-monitor}"
F="$ROOT/secrets/okta-auth.env"
VENV="$ROOT/venv-okta"
OKTA_AUTH_VERSION="0.4.0"
if [ ! -x "$VENV/bin/python" ] || ! "$VENV/bin/python" -c "import okta_auth" 2>/dev/null; then
  echo "Installing okta-auth-cli==$OKTA_AUTH_VERSION into $VENV …"
  python3 -m venv --system-site-packages "$VENV"
  "$VENV/bin/pip" install --quiet "okta-auth-cli==$OKTA_AUTH_VERSION"
fi
umask 077
mkdir -p "$ROOT/secrets"; chmod 700 "$ROOT/secrets"
echo "Your Monash Okta sign-in (password and secret are not shown while you type)."
read -rp  "Username (Monash email): " u
read -rsp "Password: " p; echo
read -rsp "TOTP secret (the text under \"Can't scan?\" when adding Google Authenticator in Okta): " t; echo
t="$(printf '%s' "$t" | tr -d ' -' | tr '[:lower:]' '[:upper:]')"
if [[ -z "$u" || -z "$p" || ! "$t" =~ ^[A-Z2-7]+=*$ ]]; then
  echo "Username and password can't be empty; the secret must be Base32 (letters A–Z and digits 2–7)." >&2; exit 1
fi
printf 'OKTA_USERNAME=%s\nOKTA_PASSWORD=%s\nOKTA_TOTP_SECRET=%s\n' "$u" "$p" "$t" > "$F.tmp"
chmod 600 "$F.tmp" && mv "$F.tmp" "$F"
unset u p t
echo "Saved to $F (readable by this user only). Trying one sign-in now …"
"$ROOT/app/scripts/okta-autologin.sh" --force && "$ROOT/app/scripts/okta-autologin.sh" --status
echo "Works? Turn on the timer: sudo systemctl enable --now monash-okta-autologin.timer"
