#!/bin/bash
# One-shot, for bedtime: stop what is playing, start the Lofi Girl sleep stream
# in mpv, and turn the screen off (audio keeps playing).
# Usage: lofi-swap.sh [delay-seconds]
url='https://www.youtube.com/watch?v=rUxyKA_-grg'
log=/mnt/d/lightd/logs/lofi-swap.log
say(){ echo "$(date '+%F %T')  $*" >>"$log"; }
[ "${1:-0}" -gt 0 ] && sleep "$1"
say 'lofi swap starting'
playerctl -a pause 2>/dev/null
pkill -u "$(id -u)" -f 'mpv --title=lofi' 2>/dev/null
systemd-run --user --quiet --collect --unit=lofi-stream -p Restart=on-failure -p RestartSec=30 \
  /usr/bin/mpv --title=lofi --no-video --no-terminal --ytdl-format=bestaudio "$url"
for _ in 1 2 3 4 5 6 7 8 9 10 11 12; do
  sleep 5
  [ "$(playerctl -p mpv status 2>/dev/null)" = Playing ] && { say 'done: lofi is playing'; break; }
done
[ "$(playerctl -p mpv status 2>/dev/null)" = Playing ] || say 'done: could not confirm playback'
DISPLAY=:0 xset dpms force off 2>/dev/null && say 'screen off'
exit 0
