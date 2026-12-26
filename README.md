# Immich Backup — Rocky Linux 9

Oct 20, 2026 · @Douglas Valenzuela

## Overview

Immich photos and database are synced nightly to TrueNAS via rclone, encrypted with rclone crypt. There is no local intermediate copy — the Rocky Linux 9 host has a single 62 GB disk, too small for a local Borg repo. Immich is pinned to `v3.3.5` (`IMMICH_VERSION` in `/opt/immich/.env`) and uses the VectorChord Postgres image `ghcr.io/immich-app/postgres:14-vectorchord0.4.3-pgvectors0.2.0`.

```
Immich (Rocky Linux 9)
  → rclone crypt (AES-256)
    → SolusBackups:immich-encrypted (TrueNAS / RustFS)
```

## Prerequisites

- Rocky Linux 9 with EPEL enabled
- Immich running via Docker Compose at `/opt/immich/`
- Immich library at `/opt/immich/library/`
- TrueNAS with RustFS accessible over the network
- An S3-compatible bucket on TrueNAS (used: `immich-encrypted`)

## Components Installed

| Package | How installed | Purpose |
| --- | --- | --- |
| `borgbackup` | `dnf install borgbackup` (EPEL) | Installed but not used — insufficient local disk space |
| `rclone` | `curl https://rclone.org/install.sh` | Syncs library to TrueNAS |

rclone remotes configured at `/root/.config/rclone/rclone.conf`:

| Remote | Type | Path |
| --- | --- | --- |
| `SolusBackups` | S3 (RustFS) | TrueNAS S3 endpoint |
| `SolusBackupCrypt` | crypt | `SolusBackups:immich-encrypted` |

## Backup Script

Script location: `/usr/local/bin/immich-backup.sh`

```bash
#!/bin/bash
set -uo pipefail

SOURCE=/opt/immich/library
COMPOSE_DIR=/opt/immich
LOG=/var/log/immich-backup.log
REMOTE=SolusBackupCrypt:
DB_BACKUP_DIR=/opt/immich/library/db-backup
DB_KEEP_DAYS=7
DUMP="$DB_BACKUP_DIR/immich-db-$(date +%Y-%m-%d).sql.gz"
TMP="$DUMP.partial"

log() { echo "=== $(date) $* ===" >> "$LOG"; }

# Only one backup at a time
exec 9>/var/lock/immich-backup.lock
flock -n 9 || { log "Another backup is already running, exiting"; exit 1; }

# Always restart Immich, even if the script fails or is interrupted
cleanup() {
  rm -f "$TMP"
  cd "$COMPOSE_DIR" && docker compose up -d >> "$LOG" 2>&1
}
trap cleanup EXIT
trap 'log "Interrupted"; exit 1' INT TERM HUP

log "Starting backup"

# 1. Stop the Immich server (postgres stays up for the dump)
cd "$COMPOSE_DIR" && docker compose stop immich-server >> "$LOG" 2>&1 || true

# 2. Dump to a temp file, then verify it before keeping it
log "Dumping database"
dump_ok=0
if docker exec immich_postgres pg_dumpall --clean --if-exists --username=postgres 2>>"$LOG" \
     | gzip > "$TMP" \
   && gzip -t "$TMP" \
   && zcat "$TMP" | tail -n 5 | grep "PostgreSQL database cluster dump complete" > /dev/null; then
  dump_ok=1
fi
if [ "$dump_ok" -ne 1 ]; then
  log "FAILED: database dump invalid, previous backups left untouched"
  exit 1
fi
mv -f "$TMP" "$DUMP"

# 3. Prune old dumps (only after a verified new one exists)
find "$DB_BACKUP_DIR" -name 'immich-db-2*.sql.gz' -mtime +"$DB_KEEP_DAYS" -delete

# 4. Sync to TrueNAS (encrypted)
log "Starting rclone sync"
rclone sync --fast-list --transfers 16 --checkers 8 --retries 3 \
  --log-file "$LOG" --log-level INFO "$SOURCE" "$REMOTE"
rc=$?
if [ "$rc" -ne 0 ]; then
  log "FAILED: rclone exited with $rc"
  exit "$rc"
fi

log "Backup complete"
```

**What each step does:**

1. Takes a lock (`flock`) so two backups can never overlap
2. Registers an exit trap that always restarts the containers, even on failure
3. Stops `immich-server` only; postgres keeps running for the dump
4. Dumps the whole cluster to a `.partial` file, then verifies it (`gzip -t` plus the end-of-dump marker) before renaming it to a dated `.sql.gz` in the library
5. Prunes dumps older than 7 days, only after a verified new dump exists
6. Syncs the library (photos + dumps) to TrueNAS through the crypt remote and fails loudly if rclone errors
7. `rclone sync` mirrors deletions: removing a file in Immich removes it from the TrueNAS copy on the next run

## Encryption

Files are encrypted with **rclone crypt** before leaving the server. Filenames, directory names, and file contents are all encrypted. The raw files on TrueNAS are unreadable without both passwords.

| Setting | Value |
| --- | --- |
| Remote | `SolusBackupCrypt:` |
| Underlying remote | `SolusBackups:immich-encrypted` |
| Filename encryption | standard |
| Directory name encryption | yes |
| Config location | `/root/.config/rclone/rclone.conf` |

**Retrieving passwords** (needed to decrypt on another machine):

```bash
# View obfuscated values
sudo cat /root/.config/rclone/rclone.conf

# Decode password
sudo rclone reveal <paste password value>

# Decode password2 (salt)
sudo rclone reveal <paste password2 value>
```

Store both decoded passwords in a password manager. Both are required to restore from backup.

## Systemd Timer

The backup runs nightly at 3:00 AM via a systemd timer (preferred over cron on RHEL/Rocky). The `Persistent=true` flag ensures the job runs on next boot if the machine was off at 3am.

`/etc/systemd/system/immich-backup.service`:

```ini
[Unit]
Description=Immich rclone encrypted backup
After=docker.service

[Service]
Type=oneshot
ExecStart=/usr/local/bin/immich-backup.sh
```

`/etc/systemd/system/immich-backup.timer`:

```ini
[Unit]
Description=Run Immich backup nightly at 3am

[Timer]
OnCalendar=*-*-* 03:00:00
Persistent=true

[Install]
WantedBy=timers.target
```

**Useful commands:**

```bash
# Check timer status
systemctl list-timers immich-backup.timer

# Run manually
sudo /usr/local/bin/immich-backup.sh

# View logs
tail -50 /var/log/immich-backup.log
```

## Monitoring & Verification

```bash
# Check last backup completed successfully
tail -20 /var/log/immich-backup.log

# Confirm encrypted files are on TrueNAS
sudo rclone ls SolusBackups:immich-encrypted | head -20

# Verify files are decryptable (should show normal filenames)
sudo rclone ls SolusBackupCrypt: | head -20

# Check all Immich containers are running after backup
docker ps | grep immich

# Check timer is scheduled
systemctl list-timers immich-backup.timer
```

A successful backup log ends with:

```
=== <date> Backup complete ===
```

## Restoring from Backup

Pick the scenario that matches what was lost. All commands run as root (or with `sudo`); `<...>` values are placeholders.

### What you need before you start

| Item | Where it lives | Notes |
| --- | --- | --- |
| rclone crypt `password` and `password2` | Password manager | **Single point of failure.** Without both, the TrueNAS copy is unreadable. |
| S3 endpoint, access key and secret for `SolusBackups` | Password manager / TrueNAS | Needed to recreate the S3 remote. |
| `/opt/immich/.env` and `docker-compose.yml` | Host only | **Not in the backup.** Keep copies in a password manager or git (without secrets). |
| Immich version | `IMMICH_VERSION` in `.env` | Restore to the same version the dump came from (currently `v3.3.5`). |

Optional hardening: copy the compose file and `.env` into the library before the sync so they travel encrypted, for example `cp /opt/immich/docker-compose.yml /opt/immich/.env /opt/immich/library/db-backup/`.

### Scenario A — Full rebuild on a new host

**1. Install Docker and rclone, then recreate the remotes.** Run `rclone config` and create `SolusBackups` (type s3, provider Other, your RustFS endpoint and keys), then `SolusBackupCrypt` (type crypt, remote `SolusBackups:immich-encrypted`, filename encryption `standard`, directory name encryption `true`, and the two **plaintext** passwords from your password manager). Check it:

```bash
rclone lsd SolusBackupCrypt:
# should list: db-backup  library  upload  thumbs  encoded-video  profile  backups
```

**2. Recreate `/opt/immich`.** Put back `docker-compose.yml` and `.env`, with `IMMICH_VERSION` pinned and the database image set to the VectorChord image from the Overview.

**3. Pull the files back.**

```bash
mkdir -p /opt/immich/library
rclone copy SolusBackupCrypt: /opt/immich/library/ --transfers 16 --progress
```

**4. Create the containers without starting Immich.** The database restore needs a fresh install: the Immich server must never have run since the containers were created. Postgres data must be empty.

```bash
cd /opt/immich
ls -A /opt/immich/postgres        # must be empty; if not: rm -rf /opt/immich/postgres
docker compose pull
docker compose create
docker start immich_postgres
sleep 10
```

**5. Restore the database.** Our dumps come from `pg_dumpall`, so connect to the `postgres` database. Set `<DB_USERNAME>` to the value in `.env` and pick the newest dump:

```bash
ls -1 /opt/immich/library/db-backup/

gunzip --stdout /opt/immich/library/db-backup/immich-db-<YYYY-MM-DD>.sql.gz \
  | sed "s/SELECT pg_catalog.set_config('search_path', '', false);/SELECT pg_catalog.set_config('search_path', 'public, pg_catalog', true);/g" \
  | docker exec -i immich_postgres psql --dbname=postgres --username=<DB_USERNAME>
```

**6. Start everything and watch the logs.**

```bash
docker compose up -d
docker logs -f immich_server     # wait for the server to finish starting (index rebuild can take a while)
```

**7. Verify.** Log in, check photo counts, and spot-check some old photos and a video. Optionally compare counts through the API (the key needs the `asset.statistics` permission):

```bash
curl -s -H "x-api-key: <API_KEY>" "http://localhost:2283/api/assets/statistics?isTrashed=false"
```

### Scenario B — Database only

Use this if the files are intact but the database is lost or corrupted. Follow Scenario A steps 4–6, using a dump from `/opt/immich/library/db-backup/`, or pull one from TrueNAS first:

```bash
rclone copy SolusBackupCrypt:db-backup /opt/immich/library/db-backup/
```

If Immich has already started against the old database, stop the stack and clear the database folder first, otherwise the restore fails with errors like `relation already exists`:

```bash
cd /opt/immich && docker compose down
rm -rf /opt/immich/postgres
docker compose create && docker start immich_postgres && sleep 10
```

### Scenario C — Files only

```bash
cd /opt/immich && docker compose stop immich-server
rclone copy SolusBackupCrypt:library /opt/immich/library/library/ --progress
rclone copy SolusBackupCrypt:upload /opt/immich/library/upload/ --progress
rclone copy SolusBackupCrypt:profile /opt/immich/library/profile/ --progress
docker compose up -d
```

Thumbnails and transcodes are in the backup too (`thumbs`, `encoded-video`). If you skip them, rerun the thumbnail and transcoding jobs from Administration > Jobs.

### Scenario D — One file or folder

Browse the decrypted view and copy out only what you need:

```bash
rclone ls SolusBackupCrypt:upload | grep -i <filename>
rclone copy SolusBackupCrypt:upload/<path> /tmp/recovered/
```

### Decrypt on another machine

With only the encrypted bucket data (for example copied to a local disk by a TrueNAS job), create a crypt remote that points at it:

```bash
rclone config
# n) New remote
# name> ImmichDecrypt
# Storage> crypt
# remote> /path/to/local/immich-encrypted
# filename_encryption> standard
# directory_name_encryption> true
# password> <decoded password from password manager>
# password2> <decoded password2 from password manager>

rclone ls ImmichDecrypt:
rclone copy ImmichDecrypt: /path/to/restore/
```

### Restore drill (do this every few months)

Prove the newest dump is good without touching production:

```bash
rclone ls SolusBackupCrypt:db-backup
rclone cat SolusBackupCrypt:db-backup/immich-db-<YYYY-MM-DD>.sql.gz | gzip -t && echo OK
rclone cat SolusBackupCrypt:db-backup/immich-db-<YYYY-MM-DD>.sql.gz | zcat | tail -3
# last line should be: PostgreSQL database cluster dump complete
```

### Things to know

- **Retention is 7 daily dumps.** The file tree is a mirror, not a history.
- **Deletions propagate.** `rclone sync` removes files from TrueNAS that you delete in Immich, including emptying the trash. A deleted photo is not recoverable from this backup.
- **Videos moved to the NAS.** The 51 videos (about 20.7 GB) removed with `immich-video-grab` on 2026-11-26 now live in `/mnt/nas/immich-videos` and are no longer in Immich or this backup. Restoring a dump older than that date shows them as missing files.
- **Version match.** Restoring into a different Immich version may need migrations; Immich tries them automatically, but a matching version is safest.
- **Built-in alternative.** Immich also writes its own dumps to `UPLOAD_LOCATION/backups` and offers a *Restore from backup* option in the web UI (maintenance mode). That is a separate path from our `pg_dumpall` dumps, which use the command-line method above.
- **Config is not backed up.** The compose file, `.env`, `rclone.conf`, systemd units and the backup script live only on the host. Keep copies elsewhere.
