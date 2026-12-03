#!/usr/bin/env bash
# SnoozeHire worker entrypoint (ADR-0005, ADR-0007, ADR-0011).
#
# Starts, for one member:
#   Xvfb :99                   the virtual display
#   chromium                   headed, persistent profile, DevTools on 127.0.0.1 only
#   socat                      relays CDP from the member network to 127.0.0.1
#   x11vnc + websockify        the noVNC sign-in view (password protected)
#   supervisor.py              runs `claude -p` for the engine (bearer token)
#
# Everything that listens outside the container binds to SNOOZEHIRE_BIND_IP, the
# worker's address on its member network, which only the engine shares. If any
# process exits, the container exits and Docker restarts it.
set -euo pipefail

: "${SNOOZEHIRE_MEMBER_ID:?set by compose}"
: "${SNOOZEHIRE_BIND_IP:?set by compose}"
: "${SNOOZEHIRE_RUNS_DIR:?set by compose}"
: "${SNOOZEHIRE_SUPERVISOR_TOKEN_FILE:?set by compose}"
CDP_PORT="${SNOOZEHIRE_CDP_PORT:-9222}"
NOVNC_PORT="${SNOOZEHIRE_NOVNC_PORT:-6080}"
VNC_PASSWORD_FILE="${SNOOZEHIRE_VNC_PASSWORD_FILE:-/run/secrets/vnc_password}"
PROFILE_DIR="${HOME}/chromium-profile"
DISPLAY_NUM=":99"

mkdir -p "${PROFILE_DIR}" "${SNOOZEHIRE_RUNS_DIR}"
# A crashed Chromium leaves a lock behind; the profile itself is kept.
rm -f "${PROFILE_DIR}/SingletonLock" "${PROFILE_DIR}/SingletonSocket" "${PROFILE_DIR}/SingletonCookie"

# So does a stopped container's Xvfb: /tmp survives `compose stop`/`start` (an update,
# a reboot), and Xvfb refuses to start while its lock exists, so the worker restarted
# forever (found live). Nothing else runs yet, so the lock is always stale here.
rm -f "/tmp/.X${DISPLAY_NUM#:}-lock" "/tmp/.X11-unix/X${DISPLAY_NUM#:}"
Xvfb "${DISPLAY_NUM}" -screen 0 1366x900x24 -nolisten tcp &
export DISPLAY="${DISPLAY_NUM}"
sleep 1

# The container is the sandbox boundary for Chromium (no-new-privileges, all
# capabilities dropped, its own networks and volume); see docs/security/threat-model.md.
# No fingerprint, user-agent or automation-flag changes: no detection evasion (§5.3).
chromium \
  --user-data-dir="${PROFILE_DIR}" \
  --remote-debugging-address=127.0.0.1 \
  --remote-debugging-port=9223 \
  --no-first-run \
  --no-default-browser-check \
  --password-store=basic \
  --no-sandbox \
  --window-size=1366,900 \
  about:blank &

socat "TCP-LISTEN:${CDP_PORT},bind=${SNOOZEHIRE_BIND_IP},fork,reuseaddr" TCP:127.0.0.1:9223 &

if [[ -s "${VNC_PASSWORD_FILE}" ]]; then
  x11vnc -display "${DISPLAY_NUM}" -localhost -rfbport 5900 -forever -shared -quiet \
    -passwdfile "${VNC_PASSWORD_FILE}" &
else
  echo "error: no VNC password file at ${VNC_PASSWORD_FILE}" >&2
  exit 1
fi
websockify --web /usr/share/novnc "${SNOOZEHIRE_BIND_IP}:${NOVNC_PORT}" 127.0.0.1:5900 &

python3 /opt/snoozehire/supervisor.py &

wait -n
echo "a worker process exited; restarting the container" >&2
exit 1
