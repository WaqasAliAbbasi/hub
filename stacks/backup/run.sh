#!/bin/sh
# Backups of every /srv/<project>/data to Spaces via restic, plus a logical
# pg_dump of any running Postgres first (a live data directory risks a torn restore),
# and each project's .release: what a fresh NixOS box redeploys from (its secrets
# still encrypted).
#
#   run.sh          back up, then apply retention: the old box's nightly unit
#   run.sh backup   back up only: the NixOS box, hourly
#   run.sh prune    apply retention only: the NixOS box, daily
set -eu

mode=${1:-all}

cd /srv/platform/backup

# Written at 0600 by `make sync`, which decrypts secrets.enc.env on your laptop.
# On NixOS, sops-nix decrypts it into /run/secrets and the unit sets BACKUP_ENV_FILE.
set -a
. "${BACKUP_ENV_FILE:-./.env}"
set +a

# The hourly backup and the daily prune can overlap; wait for the other's lock
# rather than fail.
lock="--retry-lock=30m"

backup() {
  restic snapshots "$lock" >/dev/null 2>&1 || restic init

  for cid in $(docker ps -q); do
    image=$(docker inspect -f '{{.Config.Image}}' "$cid")
    case "$image" in
      postgres:*|*/postgres:*)
        name=$(docker inspect -f '{{.Name}}' "$cid" | tr -d /)
        dumpdir="/srv/platform/backup/pg-dumps/$name"
        mkdir -p "$dumpdir"
        docker exec "$cid" sh -c 'pg_dumpall -U "$POSTGRES_USER"' > "$dumpdir/dump.sql"
        ;;
    esac
  done

  # One snapshot of everything, so "the latest snapshot" is the whole box at one
  # moment. Only directories that exist: restic fails on a missing source.
  set --
  for dir in /srv/*/data /srv/*/.release /srv/platform/backup/pg-dumps; do
    if [ -d "$dir" ]; then set -- "$@" "$dir"; fi
  done
  restic backup "$lock" --tag hub "$@"

  date -u +%Y-%m-%dT%H:%M:%SZ > /srv/platform/backup/last-success
}

prune() {
  # Grouped by tags, not paths: adding an app changes the paths, and must not
  # start a new group that the old one's retention never catches up with.
  restic forget "$lock" --group-by host,tags \
    --keep-hourly 24 --keep-daily 7 --keep-weekly 4 --keep-monthly 3 --prune
}

case "$mode" in
  all) backup; prune ;;
  backup) backup ;;
  prune) prune ;;
  *) echo "usage: run.sh [backup|prune]" >&2; exit 2 ;;
esac
