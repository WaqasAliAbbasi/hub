#!/bin/sh
# Backups of every /srv/<project>/data to Spaces via restic, and each project's
# .release: what a fresh NixOS box redeploys from (its secrets still encrypted).
# Databases are copied consistently first, since restic reading files that are being
# written can tear them: a pg_dumpall of any running Postgres, and a `VACUUM INTO` copy
# of every SQLite database under /srv/*/data. hub-restore restores from those.
#
#   run.sh backup   hourly (backup.service)
#   run.sh prune    apply retention, daily (backup-prune.service)
#
# By hand: `systemctl start backup.service`.
set -eu

mode=${1:-}

cd /srv/platform/backup

# sops-nix decrypts it into /run/secrets; the unit sets BACKUP_ENV_FILE.
set -a
. "${BACKUP_ENV_FILE:?set by the backup unit}"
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

  sqlite_failed=0
  sqlite_copies

  # One snapshot of everything, so "the latest snapshot" is the whole box at one
  # moment. Only directories that exist: restic fails on a missing source.
  set --
  for dir in /srv/*/data /srv/*/.release /srv/platform/backup/pg-dumps /srv/platform/backup/sqlite; do
    if [ -d "$dir" ]; then set -- "$@" "$dir"; fi
  done
  restic backup "$lock" --tag hub "$@"

  date -u +%Y-%m-%dT%H:%M:%SZ > /srv/platform/backup/last-success
  if [ "$sqlite_failed" -ne 0 ]; then
    echo "backed up, but $sqlite_failed SQLite database(s) only as their live files" >&2
    exit 1
  fi
}

# Whether SQLite's check finds a database sound. "TEXT value in <column>" isn't damage:
# text that looks like a number, in a column typed as one. FreshRSS's entry.hash is
# random bytes in a BINARY column, which SQLite counts as numeric, so some are bound to.
# No limit on the lines worth having: past the default 100, real damage could go unseen.
sound() {
  found=$(sqlite3 "$1" 'pragma quick_check(1000000)' < /dev/null) && [ -n "$found" ] || return 1
  bad=$(printf '%s\n' "$found" | grep -vxE 'ok|TEXT value in .*') || return 0
  printf '%s\n' "$bad" | head -n 20 >&2
  return 1
}

# A consistent copy of every SQLite database under /srv/*/data, at the same path
# under /srv/platform/backup/sqlite (so /srv/life/data/life.db is copied to
# sqlite/life/data/life.db). Found by the file's header, so a new app needs nothing.
# Rebuilt each run, so a deleted database's copy goes with it.
sqlite_copies() {
  out=/srv/platform/backup/sqlite
  rm -rf "$out.new" /srv/platform/.sqlite-copy.*
  mkdir -m 0700 "$out.new"
  find /srv/*/data -xdev -type f -size +99c \
    ! -name '*-wal' ! -name '*-shm' ! -name '*-journal' 2>/dev/null |
  while IFS= read -r db; do
    # Its 16-byte header, "SQLite format 3\0", as hex: the shell can't hold a null.
    [ "$(od -An -tx1 -N16 "$db" | tr -d ' \n')" = 53514c69746520666f726d6174203300 ] || continue
    rel=${db#/srv/}
    owner=$(stat -c %u:%g "$db")
    # As the database's owner: if sqlite3 has to create its -wal or -shm, they must
    # stay the app's, not root's. It writes into a directory of its own, under
    # /srv/platform (traversable, unlike backup/), and the copy is moved from there.
    # VACUUM INTO, not .backup: it reads one snapshot in one transaction, while
    # .backup starts over whenever the app writes, and on a busy database never ends.
    stage=$(mktemp -d /srv/platform/.sqlite-copy.XXXXXX)
    chown "$owner" "$stage"
    if timeout 600 setpriv --reuid="${owner%:*}" --regid="${owner#*:}" --clear-groups \
         sqlite3 -bail -cmd ".timeout 60000" "$db" "VACUUM INTO '$stage/copy'" < /dev/null &&
       sound "$stage/copy" &&
       # VACUUM INTO always writes a rollback-journal database; a WAL one (header
       # byte 18 is 2) is restored as WAL, as it was.
       { [ "$(od -An -tu1 -j18 -N1 "$db" | tr -d ' ')" != 2 ] ||
         [ "$(sqlite3 "$stage/copy" 'pragma journal_mode=wal' < /dev/null)" = wal ]; }; then
      mkdir -p "$out.new/$(dirname "$rel")"
      mv "$stage/copy" "$out.new/$rel"
    else
      echo "couldn't copy $db consistently; the snapshot has only its live files" >&2
      echo x >> "$out.new/.failed"
    fi
    rm -rf "$stage"
  done
  # The loop runs in a subshell (the pipe), so failures are counted in a file.
  if [ -f "$out.new/.failed" ]; then
    sqlite_failed=$(wc -l < "$out.new/.failed")
    rm "$out.new/.failed"
  fi
  rm -rf "$out"
  mv "$out.new" "$out"
}

prune() {
  # Grouped by tags, not paths: adding an app changes the paths, and must not
  # start a new group that the old one's retention never catches up with.
  restic forget "$lock" --group-by host,tags \
    --keep-hourly 24 --keep-daily 7 --keep-weekly 4 --keep-monthly 3 --prune
}

case "$mode" in
  backup) backup ;;
  prune) prune ;;
  *) echo "usage: run.sh backup|prune" >&2; exit 2 ;;
esac
