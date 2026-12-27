#!/bin/sh
# SwitchBot Video Doorbell monitor mod: 2K over the monitor's RTSP (Camera Account).
# Runs from the monitor's microSD at boot. It changes kvs_app only in RAM: a
# patched copy in /tmp is mounted over the original; the flash is never written.
# Unknown builds are left untouched. To undo: delete this folder, or create a
# file named "disable" here, then restart the monitor.
D=/mnt/sd/wlab_factory_test
LOG="$D/mod.log"
TABLE="$D/patches.txt"
[ -f "$D/disable" ] && exit 0
log() { echo "$(date) up $(awk '{print $1}' /proc/uptime) $*" >> "$LOG"; sync; }

apply() {
  prog=$1; src=/usr/bin/$prog; dst=/tmp/mod/$prog
  sum=$(md5sum "$src" | awk '{print $1}')
  grep "^$prog $sum " "$TABLE" > "/tmp/mod/$prog.todo" || { log "$prog $sum: build not in table, untouched"; return 1; }
  cp "$src" "$dst" || { log "$prog: copy failed"; return 1; }
  while read p s off len oldsum file what; do
    have=$(dd if="$dst" bs=1 skip="$off" count="$len" 2>/dev/null | md5sum | awk '{print $1}')
    if [ "$have" != "$oldsum" ]; then log "$prog: unexpected bytes for $what, untouched"; rm -f "$dst"; return 1; fi
    dd if="$D/$file" of="$dst" bs=1 seek="$off" conv=notrunc 2>/dev/null || { log "$prog: write failed"; rm -f "$dst"; return 1; }
  done < "/tmp/mod/$prog.todo"
  chmod 755 "$dst"
  mount -o bind "$dst" "$src" || { log "$prog: mount failed"; rm -f "$dst"; return 1; }
  log "$prog: patched copy mounted: $(awk '{printf "%s ", $NF}' "/tmp/mod/$prog.todo")"
  return 0
}

revert() {
  umount /usr/bin/kvs_app 2>/dev/null
  killall kvs_app 2>/dev/null
  : > "$D/disable"
  log "kvs_app kept restarting: original restored, mod disabled (delete 'disable' to retry)"
}

mkdir -p /tmp/mod
log "boot"
apply kvs_app || exit 0
sleep 2
killall kvs_app 2>/dev/null && log "kvs_app restarted on the patched copy"

# safety net: watch for repeated restarts of the patched kvs_app
sleep 60
last=$(pidof kvs_app); changes=0; i=0
while [ $i -lt 30 ]; do
  sleep 10; now=$(pidof kvs_app)
  if [ "$now" != "$last" ]; then changes=$((changes + 1)); last=$now; fi
  if [ $changes -ge 3 ]; then revert; exit 0; fi
  i=$((i + 1))
done
log "kvs_app stable for 5 minutes on the patched copy"
