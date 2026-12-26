#!/usr/bin/env python3
"""Download videos from Immich through its API, then (optionally) delete them from Immich.

Safe by default:
  (no flags)   list what would be downloaded, change nothing
  --download   download videos to DEST_DIR and verify each one against Immich's SHA-1
  --delete     move already-verified videos to Immich's trash
  --purge      with --delete, delete permanently so the space is freed right away
  --include-trashed
               also consider videos already in Immich's trash (Immich's search hides them
               otherwise), so --delete --purge can permanently remove just those videos
               without emptying the whole trash

All settings come from environment variables, loaded from a .env file with python-dotenv,
so this script can be shared without sanitizing it. See .env.example.
"""
import argparse
import base64
import hashlib
import json
import logging
import os
import shutil
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import requests
from dotenv import load_dotenv

load_dotenv()

log = logging.getLogger("immich-video-grab")
MANIFEST_NAME = ".immich-video-grab.json"
PAGE_SIZE = 250
DELETE_BATCH = 100
CHUNK = 1024 * 1024


def env_bool(name, default=False):
    value = os.getenv(name)
    if value is None or value.strip() == "":
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


def env_float(name):
    value = os.getenv(name, "").strip()
    return float(value) if value else None


def env_int(name):
    value = os.getenv(name, "").strip()
    return int(value) if value else None


class Config:
    def __init__(self):
        self.url = os.getenv("IMMICH_URL", "http://localhost:2283").strip().rstrip("/")
        self.api_key = os.getenv("IMMICH_API_KEY", "").strip()
        self.dest = Path(os.getenv("DEST_DIR", "./immich-videos")).expanduser()
        self.sentinel = os.getenv("SENTINEL_FILE", "").strip()
        self.taken_before = os.getenv("TAKEN_BEFORE", "").strip()
        self.min_size_mb = env_float("MIN_SIZE_MB")
        self.skip_favorites = env_bool("SKIP_FAVORITES", True)
        self.skip_archived = env_bool("SKIP_ARCHIVED", False)
        self.limit = env_int("LIMIT")
        self.verify = env_bool("VERIFY_CHECKSUM", True)
        self.min_free_gb = env_float("MIN_FREE_GB") or 5.0
        self.verify_tls = env_bool("VERIFY_TLS", True)

    @property
    def api(self):
        return f"{self.url}/api"


# --- small helpers -----------------------------------------------------------------
def human(num_bytes):
    value = float(num_bytes or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024


def safe_name(text):
    cleaned = "".join("_" if ch in '<>:"/\\|?*\x00' or ord(ch) < 32 else ch for ch in text)
    return cleaned.strip(" .") or "video"


def asset_size(asset):
    return ((asset.get("exifInfo") or {}).get("fileSizeInByte")) or 0


def asset_date(asset):
    raw = asset.get("fileCreatedAt") or asset.get("localDateTime") or ""
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return datetime(1970, 1, 1, tzinfo=timezone.utc)


def target_path(cfg, asset, owners):
    """DEST/<year>/<date>_<name>_<id8>.<ext>, never reusing a path that belongs to another asset.

    `owners` maps relative path -> asset id for everything already downloaded. If two assets
    would land on the same name (same file name, same day, same first 8 id characters), the
    second one gets its full id instead, so nothing is ever overwritten.
    """
    original = safe_name(asset.get("originalFileName") or "video")
    stem, ext = os.path.splitext(original)
    when = asset_date(asset)
    folder = cfg.dest / f"{when:%Y}"
    short = f"{when:%Y-%m-%d}_{stem[:100]}_{asset['id'][:8]}{ext}"
    if owners.get(str((folder / short).relative_to(cfg.dest)), asset["id"]) == asset["id"]:
        return folder / short
    return folder / f"{when:%Y-%m-%d}_{stem[:100]}_{asset['id'].replace('-', '')}{ext}"


def normalize_taken_before(value):
    if not value:
        return None
    if len(value) == 10:  # YYYY-MM-DD
        value += "T00:00:00.000Z"
    return value


# --- Immich API ------------------------------------------------------------------------
def make_session(cfg):
    session = requests.Session()
    session.headers.update({"x-api-key": cfg.api_key, "Accept": "application/json"})
    session.verify = cfg.verify_tls
    return session


def call(session, method, url, retries=3, **kwargs):
    """HTTP call with a few retries for network errors and 5xx. Auth errors fail fast."""
    last = None
    for attempt in range(1, retries + 1):
        try:
            response = session.request(method, url, timeout=(10, 120), **kwargs)
        except requests.RequestException as exc:
            last = exc
        else:
            if response.status_code in (401, 403):
                raise SystemExit(
                    f"Immich refused the request ({response.status_code}) for {method} {url}.\n"
                    "Check IMMICH_API_KEY. The key needs these permissions: "
                    "asset.read, asset.download, and asset.delete (only for --delete)."
                )
            if response.status_code < 500:
                return response
            last = RuntimeError(f"{response.status_code} from server")
        if attempt < retries:
            time.sleep(2 * attempt)
    raise RuntimeError(f"{method} {url} failed after {retries} tries: {last}")


def list_videos(cfg, session, include_trashed=False):
    """Yield every video asset owned by this key's user, page by page.

    Immich's search hides assets that are in its trash unless asked for them.
    """
    body = {"type": "VIDEO", "size": PAGE_SIZE, "page": 1, "withExif": True, "order": "asc"}
    if include_trashed:
        body["withDeleted"] = True
    taken_before = normalize_taken_before(cfg.taken_before)
    if taken_before:
        body["takenBefore"] = taken_before
    seen = 0
    while True:
        response = call(session, "POST", f"{cfg.api}/search/metadata", json=body)
        response.raise_for_status()
        assets = response.json().get("assets") or {}
        for item in assets.get("items") or []:
            seen += 1
            yield item
        next_page = assets.get("nextPage")
        if not next_page:
            break
        body["page"] = int(next_page)
    log.debug("search returned %d videos", seen)


def select_videos(cfg, session, include_trashed=False):
    """Apply the local filters and return (selected, skipped_counts)."""
    skipped = {"trashed": 0, "favorite": 0, "archived": 0, "too small": 0}
    selected = []
    min_bytes = (cfg.min_size_mb or 0) * 1024 * 1024
    for asset in list_videos(cfg, session, include_trashed):
        if asset.get("isTrashed") and not include_trashed:
            skipped["trashed"] += 1
        elif cfg.skip_favorites and asset.get("isFavorite"):
            skipped["favorite"] += 1
        elif cfg.skip_archived and (asset.get("isArchived") or asset.get("visibility") == "archive"):
            skipped["archived"] += 1
        elif min_bytes and asset_size(asset) < min_bytes:
            skipped["too small"] += 1
        else:
            selected.append(asset)
            if cfg.limit and len(selected) >= cfg.limit:
                break
    return selected, skipped


# --- manifest: which videos are verified on disk -------------------------------------------
def load_manifest(cfg):
    path = cfg.dest / MANIFEST_NAME
    if path.exists():
        return json.loads(path.read_text())
    return {}


def save_manifest(cfg, manifest):
    path = cfg.dest / MANIFEST_NAME
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(manifest, indent=1, sort_keys=True))
    tmp.replace(path)


def on_disk_ok(cfg, entry):
    path = cfg.dest / entry["path"]
    return path.is_file() and path.stat().st_size == entry["size"]


def ensure_dest_ready(cfg):
    if cfg.sentinel and not (cfg.dest / cfg.sentinel).exists():
        raise SystemExit(
            f"{cfg.sentinel} not found in {cfg.dest}. Is the network share mounted? "
            "Refusing to write so nothing lands on the local disk by mistake."
        )
    cfg.dest.mkdir(parents=True, exist_ok=True)


# --- downloading ------------------------------------------------------------------------------
def download_one(cfg, session, asset, path):
    """Stream the original to a .part file, verify its SHA-1, then move it into place."""
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_name(path.name + ".part")
    sha1 = hashlib.sha1()
    url = f"{cfg.api}/assets/{asset['id']}/original"
    with session.get(url, stream=True, timeout=(10, 300)) as response:
        if response.status_code in (401, 403):
            raise SystemExit("Immich refused the download. The API key needs the asset.download permission.")
        response.raise_for_status()
        with open(part, "wb") as handle:
            for chunk in response.iter_content(CHUNK):
                handle.write(chunk)
                sha1.update(chunk)
    size = part.stat().st_size
    digest = base64.b64encode(sha1.digest()).decode()
    if cfg.verify and asset.get("checksum") and digest != asset["checksum"]:
        part.unlink(missing_ok=True)
        raise RuntimeError("checksum mismatch: the downloaded file does not match Immich's copy")
    part.replace(path)
    return size, digest


def run_download(cfg, session, selected, manifest):
    todo = []
    for asset in selected:
        entry = manifest.get(asset["id"])
        if entry and on_disk_ok(cfg, entry):
            continue
        todo.append(asset)
    total = sum(asset_size(a) for a in todo)
    log.info("%d to download (%s); %d already on disk", len(todo), human(total), len(selected) - len(todo))

    owners = {entry["path"]: asset_id for asset_id, entry in manifest.items()}
    done = failed = 0
    for index, asset in enumerate(todo, 1):
        path = target_path(cfg, asset, owners)
        need = asset_size(asset)
        free = shutil.disk_usage(cfg.dest).free
        if free - need < cfg.min_free_gb * 1024 ** 3:
            log.error("stopping: only %s free on the destination (MIN_FREE_GB=%s)", human(free), cfg.min_free_gb)
            break
        log.info("[%d/%d] %s (%s)", index, len(todo), path.name, human(need))
        try:
            size, digest = download_one(cfg, session, asset, path)
        except SystemExit:
            raise
        except Exception as exc:
            failed += 1
            log.error("failed %s: %s", asset["id"], exc)
            continue
        manifest[asset["id"]] = {
            "path": str(path.relative_to(cfg.dest)),
            "size": size,
            "sha1": digest,
            "name": asset.get("originalFileName"),
            "downloaded": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        owners[manifest[asset["id"]]["path"]] = asset["id"]
        save_manifest(cfg, manifest)  # after every file, so a crash loses nothing
        done += 1
    log.info("downloaded %d, failed %d", done, failed)
    return failed


# --- deleting ----------------------------------------------------------------------------------------
def run_delete(cfg, session, selected, manifest, purge):
    safe = [a for a in selected
            if a["id"] in manifest and on_disk_ok(cfg, manifest[a["id"]])]
    unsafe = len(selected) - len(safe)
    if unsafe:
        log.warning("%d selected videos are not verified on disk yet and will be left alone", unsafe)
    if not safe:
        log.info("nothing to delete")
        return
    freed = sum(manifest[a["id"]]["size"] for a in safe)
    mode = "PERMANENTLY" if purge else "to Immich's trash"
    log.info("deleting %d videos (%s) %s", len(safe), human(freed), mode)
    ids = [a["id"] for a in safe]
    for start in range(0, len(ids), DELETE_BATCH):
        batch = ids[start:start + DELETE_BATCH]
        response = call(session, "DELETE", f"{cfg.api}/assets", json={"ids": batch, "force": purge})
        if response.status_code in (400, 404):
            raise SystemExit(f"Immich rejected the delete: {response.status_code} {response.text[:200]}")
        response.raise_for_status()
        for asset_id in batch:
            manifest[asset_id]["deleted_from_immich"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        save_manifest(cfg, manifest)
    if not purge:
        log.info("they are in Immich's trash; space is freed when the trash is emptied "
                 "(Administration > Settings > Trash, or re-run with --purge)")
    else:
        log.info("done; Immich removes the files from its library in the background")


# --- main --------------------------------------------------------------------------------------------------
def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--download", action="store_true", help="download and verify the selected videos")
    parser.add_argument("--delete", action="store_true", help="move verified videos to Immich's trash")
    parser.add_argument("--purge", action="store_true", help="with --delete: delete permanently")
    parser.add_argument("--yes", action="store_true", help="don't ask for confirmation before deleting")
    parser.add_argument("--include-trashed", action="store_true",
                        help="also consider videos already in Immich's trash (needed to --purge them). "
                             "Only videos this script has downloaded and verified are ever deleted.")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
    if args.purge and not args.delete:
        parser.error("--purge only makes sense together with --delete")

    cfg = Config()
    if not cfg.api_key:
        raise SystemExit("IMMICH_API_KEY is not set. Put it in .env (see .env.example).")
    session = make_session(cfg)

    selected, skipped = select_videos(cfg, session, args.include_trashed)
    total = sum(asset_size(a) for a in selected)
    log.info("found %d videos to consider (%s)", len(selected), human(total))
    extras = ", ".join(f"{count} {why}" for why, count in skipped.items() if count)
    if extras:
        log.info("skipped: %s", extras)

    if not (args.download or args.delete):
        log.info("dry run: nothing changed. Add --download to fetch them.")
        return 0

    ensure_dest_ready(cfg)
    manifest = load_manifest(cfg)
    failed = 0
    if args.download:
        failed = run_download(cfg, session, selected, manifest)
    if args.delete:
        if failed:
            log.error("%d downloads failed; skipping the delete step so nothing unverified is removed", failed)
            return 1
        if not args.yes:
            kind = "PERMANENTLY delete" if args.purge else "move to trash"
            try:
                answer = input(f"About to {kind} the verified videos in Immich. Type 'yes' to continue: ")
            except EOFError:  # no terminal (cron, pipe): never delete without an explicit --yes
                answer = ""
            if answer.strip() != "yes":
                log.info("cancelled (use --yes to skip the prompt in scripts)")
                return 1
        run_delete(cfg, session, selected, manifest, args.purge)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
