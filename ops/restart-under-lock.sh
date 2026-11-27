#!/bin/bash
# bot-ops restart helper — always run under: flock -n ~/workspace/bot-ops/launch.lock bash <this>
set -u
LOG="$HOME/workspace/bot-ops/live-bot.log"
before=$(grep -c "Logged in as" "$LOG")
echo "BEFORE=$before"
pkill -f 'run_bot_live\.py$' || true
sleep 5
if pgrep -f 'run_bot_live\.py$' >/dev/null; then
  echo "residual found, waiting 10s"
  sleep 10
  pkill -f 'run_bot_live\.py$' || true
  sleep 5
fi
if pgrep -f 'run_bot_live\.py$' >/dev/null; then echo "STILL-RESIDUAL"; else echo "CLEAN"; fi
# 2026-09-28 lesson: close every fd>2 before launching so the bot can never inherit the launch lock
for fd in $(ls /proc/$$/fd); do
  case "$fd" in
    0|1|2) ;;
    *) eval "exec $fd>&-" 2>/dev/null ;;
  esac
done
cd "$HOME/workspace/treeProjectDiscordBot"
export NO_PROXY="localhost,127.0.0.1,::1" no_proxy="localhost,127.0.0.1,::1"
setsid nohup .review-venv/bin/python "$HOME/workspace/bot-ops/run_bot_live.py" >> "$LOG" 2>&1 < /dev/null &
echo "STARTED_PID=$!"
