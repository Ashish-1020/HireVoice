#!/bin/sh
# Compressed logical backup of the HireVoice database, rotated after 14 days.
#   ./scripts/backup_db.sh [backup_dir]          (run from the project dir, e.g. via cron)
# Restore:
#   gunzip -c backups/hirevoice-YYYYmmdd-HHMMSS.sql.gz | docker compose exec -T db psql -U hirevoice -d hirevoice
# Backups contain candidate personal data: store them encrypted, with access control.
set -eu
DIR="${1:-./backups}"
mkdir -p "$DIR"
STAMP="$(date +%Y%m%d-%H%M%S)"
OUT="$DIR/hirevoice-$STAMP.sql.gz"
docker compose exec -T db sh -c 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" --no-owner --clean --if-exists' | gzip -9 > "$OUT"
echo "backup written: $OUT ($(du -h "$OUT" | cut -f1))"
find "$DIR" -name 'hirevoice-*.sql.gz' -mtime +14 -delete
