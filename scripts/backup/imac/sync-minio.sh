#!/bin/sh
# Daily off-mini backup of the portfolio MinIO bucket (site uploads) to the iMac
# NAS. Runs on the iMac from cron at noon; installed at
# /home/nathan/site-backup/sync-minio.sh with a mode-600 .env beside it holding
# MINIO_ENDPOINT / MINIO_ACCESS_KEY / MINIO_SECRET_KEY (/ MINIO_BUCKET).
#
# History: until 2026-12-21 this mirrored into the static failover's web root.
# The failover was retired that day; this is now a backup only, and nothing
# here is served by anything.
#
# Two destinations:
#   UPLOADS_BACKUP  everything except journal/: a mirror of the bucket's current
#                   state (--remove prunes objects deleted on the mini).
#   JOURNAL_BACKUP  journal/ (private voice-journal audio and photos): no
#                   --remove, so a delete on the mini never deletes the backup.
set -eu

DIR="$(cd "$(dirname "$0")" && pwd)"
. "$DIR/.env"

: "${MINIO_ENDPOINT:?}"; : "${MINIO_ACCESS_KEY:?}"; : "${MINIO_SECRET_KEY:?}"
BUCKET="${MINIO_BUCKET:-portfolio}"
UPLOADS_BACKUP="${UPLOADS_BACKUP:-/mnt/nas/backups/portfolio/minio-uploads}"
JOURNAL_BACKUP="${JOURNAL_BACKUP:-/mnt/nas/backups/journal}"

# Never write into an unmounted NAS path (that would fill the system disk).
mountpoint -q /mnt/nas || { echo "$(date -u +%FT%TZ) ERROR: /mnt/nas is not mounted" >&2; exit 1; }

mkdir -p "$UPLOADS_BACKUP" "$JOURNAL_BACKUP"
mc alias set mini "http://$MINIO_ENDPOINT" "$MINIO_ACCESS_KEY" "$MINIO_SECRET_KEY" >/dev/null
mc mirror --overwrite --remove --exclude "journal/*" "mini/$BUCKET" "$UPLOADS_BACKUP"
mc mirror --overwrite "mini/$BUCKET/journal" "$JOURNAL_BACKUP"
echo "$(date -u +%FT%TZ) minio backup complete: uploads $(find "$UPLOADS_BACKUP" -type f | wc -l | tr -d ' ') objects, $(du -sh "$UPLOADS_BACKUP" | cut -f1); journal $(find "$JOURNAL_BACKUP" -type f | wc -l | tr -d ' ') objects, $(du -sh "$JOURNAL_BACKUP" | cut -f1)"
