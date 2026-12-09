#!/usr/bin/env bash
# Start the crank monitor.
#   ./run.sh           real rig: usb-reading.py serves the dashboard and data on :8080
#   ./run.sh --mock    no hardware: simulated crank + battery
#   PORT=8081 ./run.sh   use another port
#
# Any extra arguments go to usb-reading.py, e.g.  ./run.sh --i2c-addr 0x40
cd "$(dirname "$0")" || exit 1

PORT="${PORT:-8080}"

port_open() {
  python3 - "$1" <<'EOF'
import socket, sys
s = socket.socket(); s.settimeout(0.5)
sys.exit(0 if s.connect_ex(("127.0.0.1", int(sys.argv[1]))) == 0 else 1)
EOF
}

print_urls() {
  echo ""
  echo "Dashboard is up:"
  echo "  on the Pi:           http://localhost:$PORT"
  for ip in $(hostname -I 2>/dev/null); do
    case "$ip" in *:*) ;; *) echo "  from another device: http://$ip:$PORT" ;; esac
  done
  echo "  (Ctrl+C to stop)"
}

# Wait for $2 (a PID) to open port $1; report if it dies first.
wait_for() {
  for _ in $(seq 1 30); do
    port_open "$1" && return 0
    kill -0 "$2" 2>/dev/null || return 1
    sleep 0.5
  done
  port_open "$1"
}

if port_open "$PORT"; then
  echo "ERROR: port $PORT is already in use (an earlier run still going?)"
  echo "  Stop it with:  pkill -f usb-reading.py; pkill -f energy_bridge.py"
  echo "  or use another port:  PORT=8081 ./run.sh"
  exit 1
fi

if [ "$1" = "--mock" ]; then
  # Simulated reader on :8000, bridge serves the dashboard.
  python3 mock_usb_reading.py > /tmp/crank-mock.log 2>&1 &
  MOCK_PID=$!
  trap 'kill $MOCK_PID $APP_PID 2>/dev/null' EXIT
  trap 'exit 0' INT TERM
  python3 energy_bridge.py --port "$PORT" --simulate-battery &
  APP_PID=$!
else
  if [ ! -f usb-reading.py ]; then
    echo "ERROR: usb-reading.py not found in $(pwd)"; exit 1
  fi
  if ! grep -q "/api/dashboard" usb-reading.py; then
    echo "ERROR: this usb-reading.py is an older version without the dashboard API."
    echo "  Replace it with the usb-reading.py from this project."
    exit 1
  fi
  trap 'kill $APP_PID 2>/dev/null' EXIT
  trap 'exit 0' INT TERM
  python3 usb-reading.py --port "$PORT" "$@" &
  APP_PID=$!
fi

if wait_for "$PORT" "$APP_PID"; then
  print_urls
  wait "$APP_PID"
else
  echo "ERROR: the dashboard didn't start (see the error above)."
  exit 1
fi
