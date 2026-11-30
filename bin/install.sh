#!/bin/bash
# Install `bus` for yourself from this checkout, pinned to a v2 board. Run as yourself; rerun to update.
#   bin/install.sh [--board <board-dir> [--board-owner <user>]] [--no-timer] [--no-auto-upgrade]
# Copies this checkout's build to ~/.local/share/agent-bus/builds/<commit12>/ (chmod go-w), points ~/.local/bin/bus at
# it, records the board's path, inode and filesystem id in ~/.config/agent-bus/board.conf, and writes the adopt timer
# (bus-adopt.timer, every 30 s on the board's host only: home directories may be shared across nodes). Nothing runs
# from the board itself. Then run the setup block in README.md (enable the timer, `bus doctor`).
set -eu
src=$(cd "$(dirname "$0")/.." && pwd)
board=/scratch/agent-bus-v2; owner=""; timer=1; upgrade=_auto-upgrade-setup
while [ $# -gt 0 ]; do
  case $1 in
    --board) board=$2; shift 2 ;;
    --board-owner) owner=$2; shift 2 ;;
    --no-timer) timer=""; shift ;;
    --no-auto-upgrade) upgrade=off; shift ;;
    *) echo "usage: $0 [--board <board-dir> [--board-owner <user>]] [--no-timer] [--no-auto-upgrade]"; exit 2 ;;
  esac
done
[ -n "$board" ] || { echo "need --board <v2-board-dir>"; exit 2; }
[ -f "$board/config" ] || { echo "$board is not a v2 board (no config); setup-board.sh creates one"; exit 2; }
py=/usr/bin/python3
[ -x "$py" ] || py=$(command -v python3)
fqdn=$("$py" -IB "$src/bin/bus" _install --src "$src" --board "$board" --board-owner "$owner" --print-host)
bin=${AGENT_BUS_BIN:-$HOME/.local/bin/bus}
host=${fqdn%%.*}
echo "installed $(readlink "$bin") as $bin; board pinned in ${AGENT_BUS_CONFIG:-$HOME/.config/agent-bus}/board.conf"
"$py" -IB "$bin" sampler --install-service
if [ -n "$timer" ]; then
  name=${AGENT_BUS_TIMER:-bus-adopt}
  U=${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user
  mkdir -p "$U"
  envs=$(env | grep '^AGENT_BUS_' | grep -v '^AGENT_BUS_TIMER=' | sed 's/^/Environment=/' || true)
  cat > "$U/$name.service" <<UNIT
[Unit]
Description=agent-bus: supervise every run of mine on $host that has no supervisor
ConditionHost=$fqdn

[Service]
Type=oneshot
$envs
ExecStart=$py -IB $bin adopt --all
TimeoutStartSec=60
UNIT
  cat > "$U/$name.timer" <<UNIT
[Unit]
Description=agent-bus adopt every 30 s on $host
ConditionHost=$fqdn

[Timer]
OnActiveSec=10
OnUnitActiveSec=30
AccuracySec=5

[Install]
WantedBy=timers.target
UNIT
  systemctl --user daemon-reload 2>/dev/null || echo "note: no user manager reachable now; run the setup block on $host"
  echo "adopt timer written: $U/$name.timer (ConditionHost=$fqdn); enable it: systemctl --user enable --now $name.timer"
fi
if [ "$upgrade" = off ]; then
  "$py" -IB "$bin" auto-upgrade off
else
  "$py" -IB "$bin" _auto-upgrade-setup
fi
cat <<EOF2

Claude Code stop hook (so a session learns of a release of its runs), in ~/.claude/settings.json:
  "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "$bin stop-hook"}]}]}
Check the install: $bin doctor
EOF2
