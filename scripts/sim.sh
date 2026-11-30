#!/usr/bin/env bash
# Fly ArduCopter SITL from the dashboard, on the Pi.
#
#   ./scripts/sim.sh --build    once: build the simulator for this Pi (15-30 minutes)
#   ./scripts/sim.sh            switch the dashboard to the simulator; Ctrl+C switches back
#
# While it runs, drone01.<domain> shows a simulated quad over ArduPilot's test
# field in Australia instead of the real one, and the Control card works (after
# you sign in). The real quad's service is stopped meanwhile and started again
# when you press Ctrl+C or close the SSH tab. The camera keeps running.
#
# The simulator and dashboard stop with this script, so keep the SSH tab open.
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
AP="${ARDUPILOT_DIR:-$HOME/ardupilot}"
BIN="$AP/build/sitl/bin/arducopter"
PY="$REPO/.venv/bin"

if [[ "${1:-}" == "--build" ]]; then
  if [[ ! -d "$AP" ]]; then
    echo "Downloading ArduPilot (Copter-4.5) into $AP ..."
    git clone --depth 1 --branch Copter-4.5 --recurse-submodules --shallow-submodules \
      https://github.com/ArduPilot/ardupilot.git "$AP"
  fi
  if ! command -v g++ >/dev/null || ! command -v make >/dev/null; then
    # sudo can't ask for a password in the background (nohup): fail instead of hanging.
    sudo -n true 2>/dev/null || { echo "Run 'sudo -v' first so the build can install g++." >&2; exit 1; }
    sudo apt-get install -y --no-install-recommends g++ make >/dev/null
  fi
  # ArduPilot's code generators need empy 3 and pkg_resources (gone from setuptools 81+,
  # and not in a Python 3.12+ venv by default).
  "$PY/pip" install --quiet "empy==3.3.4" pexpect future "setuptools<81"
  cd "$AP"
  export PATH="$PY:$PATH"   # waf needs the Python that has empy
  ./waf configure --board sitl
  ./waf copter -j"$(nproc)"
  echo
  echo "Built $BIN"
  echo "Now run: $REPO/scripts/sim.sh"
  exit 0
fi

if [[ ! -x "$BIN" ]]; then
  echo "No simulator yet. Build it once with: $REPO/scripts/sim.sh --build" >&2
  exit 1
fi

restore() {
  trap - EXIT INT TERM HUP
  echo
  echo "Stopping the simulator and switching back to the real quad..."
  [[ -n "${dash:-}" ]] && kill "$dash" 2>/dev/null || true
  ARDUCOPTER_BIN="$BIN" "$REPO/scripts/sitl.sh" --stop >/dev/null || true
  wait 2>/dev/null || true
  sudo systemctl start quad-controller
  echo "Back on the real quad."
}
trap restore EXIT INT TERM HUP

echo "Stopping the real quad's service (it holds port 8000)..."
sudo systemctl stop quad-controller

ARDUCOPTER_BIN="$BIN" SITL_SPEEDUP=1 "$REPO/scripts/sitl.sh" --background --no-mavproxy

echo
echo "Dashboard on the simulator: open https://drone01.<your domain>/ and sign in."
echo "Press Ctrl+C here to switch back to the real quad."
echo
"$PY/quadctl" run --target sitl --connection tcp:127.0.0.1:5760 &
dash=$!
wait "$dash"
