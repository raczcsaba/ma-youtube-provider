#!/bin/sh
# Re-inject the "YouTube (videos)" provider into the Music Assistant container.
#
# MA only loads providers from its own package folder, which is wiped whenever
# the container is recreated (MA updates, restarting the add-on from the HA UI).
# This script copies the provider back from MA's persistent /data folder and
# restarts the container (a plain `docker restart` keeps the copied files).
# Run it from cron every couple of minutes; it does nothing when all is fine.
#
# Modes:
#   * Proxmox host with Home Assistant OS in a VM:  PVE_VMID=<vmid> (uses qm guest exec)
#   * Any host with direct docker access:            leave PVE_VMID empty
#
# Settings (environment variables or edit the defaults):
PVE_VMID="${PVE_VMID:-}"                                    # e.g. 100
MA_CONTAINER="${MA_CONTAINER:-app_d5369777_music_assistant}"   # HAOS app container (older HAOS: addon_d5369777_...)
SRC_DIR="${SRC_DIR:-/data/custom_providers/youtube}"         # path INSIDE the MA container
LOG_TAG="${LOG_TAG:-ma-youtube-inject}"

PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin

INNER='
C='"$MA_CONTAINER"'
S='"$SRC_DIR"'
docker inspect -f "{{.State.Running}}" $C 2>/dev/null | grep -q true || exit 0
P=$(docker exec $C sh -c "ls -d /app/venv/lib/python3*/site-packages/music_assistant/providers | head -1") || exit 0
[ -n "$P" ] || exit 0
# note: inside the MA image `test` is a python script, so use [ ] via sh
docker exec $C sh -c "[ -f $S/__init__.py ]" || exit 0
docker exec $C sh -c "cmp -s $S/__init__.py $P/youtube/__init__.py && cmp -s $S/manifest.json $P/youtube/manifest.json" && exit 0
docker exec $C sh -c "rm -rf $P/youtube && cp -r $S $P/youtube" && docker restart $C >/dev/null && echo INJECTED
'

if [ -n "$PVE_VMID" ]; then
  OUT=$(qm guest exec "$PVE_VMID" --timeout 90 -- sh -c "$INNER" 2>&1)
  OK_PATTERN='"exitcode" : 0'
else
  OUT=$(sh -c "$INNER" 2>&1) && OUT="$OUT
exitcode 0"
  OK_PATTERN='exitcode 0'
fi

case "$OUT" in
  *INJECTED*) logger -t "$LOG_TAG" "provider re-injected, MA container restarted" ;;
  *"$OK_PATTERN"*) ;;
  *) logger -t "$LOG_TAG" "check failed: $(echo "$OUT" | tr '\n' ' ' | cut -c1-300)" ;;
esac
