#!/bin/sh
# Nightly copy of the CloudNativePG backup bucket to nas202, so the backups
# outlive the cluster and its Ceph (README.md, "The copy on nas202"). Run by
# the pg-backup-copy CronJob in the rclone image. rclone reaches the bucket
# as remote "src" and the nas202 SMB share SHARE as remote "dst"
# (RCLONE_CONFIG_SRC_* and RCLONE_CONFIG_DST_* env): nothing is mounted.
# SMB_PASS is the share user's password in plain text; rclone wants it
# obscured, which this script does.
#
# rclone sync mirrors the whole bucket (both servers' base backups, WAL and
# keep annotations) into SHARE/cnpg-backups. A file the bucket no longer
# has, or a changed one, is not deleted there but moved to
# SHARE/cnpg-backups-deleted/<date>, and those folders go after TRASH_DAYS
# days: a bad night in the bucket can be undone from nas202 for that long.
#
# It refuses to run when the share cannot be written, or when the bucket
# lacks a server's base backups (syncing an empty source would empty the
# copy). Afterwards it checks that every file the bucket had when the sync
# started is on nas202 with the same size. Every failure posts to ntfy
# (NTFY_URL) and exits 1.
set -u

BUCKET=${BUCKET:?BUCKET is not set}
SHARE=${SHARE:?SHARE is not set}
SRC="src:$BUCKET"
DEST="dst:$SHARE/cnpg-backups"
TRASH="dst:$SHARE/cnpg-backups-deleted"
TRASH_DAYS=${TRASH_DAYS:-30}
SERVERS=${SERVERS:-postgres immich}
TODAY=$(date +%Y-%m-%d)
OUT=/tmp/rclone.log

log() { echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) $*"; }

alert() {
    log "ALERT: $1"
    log "$2"
    if [ -z "${NTFY_URL:-}" ]; then
        log "NTFY_URL is not set: the alert was only logged"
        return 0
    fi
    wget -q -O /dev/null -T 15 --header "Title: $1" --header "Priority: high" \
        --header "Tags: warning" --post-data "$2" "$NTFY_URL" || log "ntfy push failed"
}

fail() {
    alert "Postgres backup copy to nas202 failed" "$1"
    exit 1
}

# rclone, with the tail of its output in the log and in any alert
rc_run() {
    what=$1
    shift
    rclone "$@" >"$OUT" 2>&1
    status=$?
    tail -n 5 "$OUT"
    [ "$status" -eq 0 ] || fail "rclone $what exited $status: $(tail -n 3 "$OUT" | tr '\n' ' ')"
}

if [ -n "${SMB_PASS:-}" ]; then
    RCLONE_CONFIG_DST_PASS=$(printf '%s' "$SMB_PASS" | rclone obscure -) ||
        fail "rclone could not obscure the SMB password"
    export RCLONE_CONFIG_DST_PASS
    unset SMB_PASS
fi

probe="dst:$SHARE/.pg-backup-copy-probe"
{ rclone touch "$probe" && rclone deletefile "$probe"; } >"$OUT" 2>&1 ||
    fail "cannot write to the nas202 share $SHARE: $(tail -n 3 "$OUT" | tr '\n' ' ')"

for server in $SERVERS; do
    list=$(rclone lsf --dirs-only "$SRC/$server/base/" 2>"$OUT") ||
        fail "rclone could not list the $server base backups: $(tail -n 3 "$OUT" | tr '\n' ' ')"
    count=$(printf '%s\n' "$list" | grep -c .)
    [ "$count" -gt 0 ] || fail "the bucket has no $server base backups, so nothing was synced and the copy on nas202 is unchanged. Check the bucket and the ObjectStores."
    log "$server: $count base backups in the bucket"
done

started=$(date +%s)
log "sync $SRC -> $DEST (replaced or removed files go to $TRASH/$TODAY)"
rc_run sync sync "$SRC" "$DEST" --backup-dir "$TRASH/$TODAY" --fast-list \
    --transfers 4 --checkers 16 --stats 0 --stats-one-line -v
# WAL keeps arriving every few minutes: check only what existed a minute
# before the sync started
age=$(( $(date +%s) - started + 60 ))
log "check: every file older than ${age}s is on nas202 with the same size"
rc_run check check "$SRC" "$DEST" --one-way --size-only --fast-list --min-age "${age}s"

# Trash folders are named by date: purge those older than TRASH_DAYS
cutoff=$(date -u -d "@$(( $(date +%s) - TRASH_DAYS * 86400 ))" +%Y%m%d)
rc_run mkdir mkdir "$TRASH"
dirs=$(rclone lsf --dirs-only "$TRASH" 2>"$OUT") ||
    fail "rclone could not list $TRASH: $(tail -n 3 "$OUT" | tr '\n' ' ')"
for name in $dirs; do
    name=${name%/}
    case $name in
        [0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]) ;;
        *) continue ;;
    esac
    if [ "$(printf '%s' "$name" | tr -d -)" -lt "$cutoff" ]; then
        log "purge $TRASH/$name (older than $TRASH_DAYS days)"
        rc_run purge purge "$TRASH/$name"
    fi
done
log "ok"
