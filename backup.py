"""Copies of the database, because there were none.

Everything captured lives in one SQLite file on one Render disk. There was no
snapshot, no dump and no export of it anywhere — a corrupted file or a deleted
disk took every account's work with it, and it was the only failure on the
list that could not be undone.

SQLite's backup API rather than copying the file: it takes a consistent
snapshot of a live database, which `cp` does not. A copy taken mid-write is a
copy of a half-written database, and the moment you need it is the moment you
find out.

READ THIS BEFORE TRUSTING IT
----------------------------
A backup on the same disk protects against the database being corrupted,
truncated or wrongly deleted. It does NOT protect against losing the disk,
because it is on the disk. Offsite is a decision only the operator can make —
it needs credentials for somewhere else — so `latest()` exists to hand the
newest snapshot to the admin page for download, which is the offsite copy a
person can actually make today.

Snapshots are gzipped (`outlier-<stamp>.db.gz`). To put one back: download it,
`gunzip` it, and replace the database file — or call `restore_to` for the same
thing in one step. Nothing in the app overwrites the live database; a restore is
deliberately a decision somebody makes with their hands.
"""

import glob
import gzip
import hashlib
import hmac
import logging
import os
import shutil
import sqlite3
import time
from datetime import datetime, timezone
from urllib.parse import quote, urlparse

import db

log = logging.getLogger("tallgrass.backup")

BACKUP_DIR = os.path.join(db.DATA_DIR, "backups")

# Enough history to survive a bad day going unnoticed over a weekend, few
# enough that a 1GB disk is not filled by copies of itself.
KEEP = 7

# Snapshots are gzipped, which is the difference between this feature being
# affordable and being the thing that fills the disk.
#
# A SQLite file is mostly text and empty page padding; gzip takes it to roughly
# a fifth to a tenth. Seven uncompressed copies of a 60MB database is 420MB on a
# 1GB disk that also holds the database itself and up to 400MB of cached post
# images — and NOTHING anywhere checked free space, so the first symptom of
# running out would have been writes failing: captures lost, silently, for
# everyone. Compressed, the same history is nearer 50MB.
SUFFIX = ".db.gz"

# A second ceiling, in bytes, because "seven" says nothing about size: seven
# snapshots of a database that has grown tenfold is the same problem again.
# Whichever limit bites first wins.
BUDGET_BYTES = 200 * 1024 * 1024

# Never write a snapshot that could be the thing that fills the disk. VACUUM
# INTO needs room for a whole copy before it is compressed, so the requirement
# is the database's own size with headroom on top.
MIN_FREE_MULTIPLE = 2.5
MIN_FREE_FLOOR = 50 * 1024 * 1024


def _stamp():
    return time.strftime("%Y%m%d-%H%M%S", time.gmtime())


def _db_bytes():
    try:
        return os.path.getsize(db.DB_PATH)
    except OSError:
        return 0


def _free_bytes(path=None):
    """Free space on the disk holding the data directory, or None if unknown."""
    try:
        return shutil.disk_usage(path or db.DATA_DIR).free
    except Exception:                         # noqa: BLE001 - never a hard failure
        return None


def _needed_free():
    return max(int(_db_bytes() * MIN_FREE_MULTIPLE), MIN_FREE_FLOOR)


def dir_bytes(path):
    """Total size of the files directly inside `path`. 0 if unreadable."""
    total = 0
    try:
        with os.scandir(path) as entries:
            for entry in entries:
                try:
                    if entry.is_file():
                        total += entry.stat().st_size
                except OSError:
                    continue
    except OSError:
        return 0
    return total


def storage():
    """What is on the disk, for the admin page.

    The image cache has been reported for a while; the database and its
    snapshots never were, and they are the two that grow without anybody
    choosing to. Free space was not shown at all, which is the number that
    decides whether the next capture succeeds.
    """
    try:
        import images
        image_bytes, image_count = images.usage()
    except Exception:                         # noqa: BLE001
        image_bytes, image_count = 0, 0

    free = _free_bytes()
    backups = dir_bytes(BACKUP_DIR)
    database = _db_bytes()
    return {
        "db_bytes": database,
        "backup_bytes": backups,
        "backup_budget": BUDGET_BYTES,
        "image_bytes": image_bytes,
        "image_count": image_count,
        "free_bytes": free,
        "used_bytes": database + backups + image_bytes,
        # What run() will refuse below, so the page can say so before it bites
        # rather than after.
        "needed_free": _needed_free(),
        "low": free is not None and free < _needed_free(),
    }


def run():
    """Take one snapshot and prune old ones. Returns (path, error)."""
    try:
        os.makedirs(BACKUP_DIR, exist_ok=True)
    except OSError as exc:
        return None, "Could not create %s: %s" % (BACKUP_DIR, exc)

    # Pruned first, so yesterday's copies are not competing for the space this
    # one needs.
    prune()

    free = _free_bytes()
    needed = _needed_free()
    if free is not None and free < needed:
        return None, (
            "Not enough disk space for a snapshot: %d MB free, %d MB needed. "
            "Old snapshots have already been pruned, so the database itself is "
            "what is filling the disk." % (free // 1048576, needed // 1048576))

    # The stamp is only accurate to the second, so pressing "Back up now" in
    # the same second as the automatic one would collide. A suffix rather than
    # a finer clock, because the name is meant to be readable.
    target = os.path.join(BACKUP_DIR, "outlier-%s%s" % (_stamp(), SUFFIX))
    attempt = 1
    while os.path.exists(target) and attempt < 100:
        target = os.path.join(BACKUP_DIR,
                              "outlier-%s-%d%s" % (_stamp(), attempt, SUFFIX))
        attempt += 1

    # The backup API writes a real database file; it cannot write into a gzip
    # stream. So the snapshot is taken uncompressed next to its final name and
    # compressed straight afterwards, and the uncompressed one is removed
    # whatever happens — a half-finished pair on a disk this small is the
    # problem this whole change is about.
    raw = target[:-3]                          # ".db.gz" -> ".db"
    source = None
    dest = None
    try:
        # A separate connection, so this cannot inherit a transaction.
        # backup() copies pages under a read lock: a consistent snapshot,
        # not a copy of a file that is mid-write.
        source = sqlite3.connect(db.DB_PATH, timeout=30)
        dest = sqlite3.connect(raw)
        _copy_database(source, dest)
    except Exception as exc:                  # noqa: BLE001 - reported, not raised
        _remove(raw)
        return None, "Backup failed: %s" % exc
    finally:
        if dest is not None:
            dest.close()
        if source is not None:
            source.close()

    try:
        with open(raw, "rb") as plain, gzip.open(target, "wb", compresslevel=6) as gz:
            shutil.copyfileobj(plain, gz, length=1024 * 1024)
    except Exception as exc:                  # noqa: BLE001
        _remove(raw)
        _remove(target)
        return None, "Could not compress the snapshot: %s" % exc
    finally:
        _remove(raw)

    # Measured BEFORE pruning. It was measured after, so when prune removed
    # the wrong file the log cheerfully reported 0 bytes for a snapshot that
    # no longer existed.
    size = os.path.getsize(target) if os.path.exists(target) else 0
    prune()
    if not os.path.exists(target):
        return None, "The snapshot was written but then removed by retention."
    log.info("backup written: %s (%d bytes compressed, database is %d bytes)",
             target, size, _db_bytes())
    maybe_upload(target)
    return target, None


def _copy_database(source, dest):
    """Consistent page copy. Tests replace this to prove the API is the path."""
    source.backup(dest)


def _remove(path):
    try:
        os.remove(path)
    except OSError:
        pass


def _by_age():
    """Snapshot paths, oldest first, ordered by MODIFICATION TIME.

    Not by filename. The stamp is second-resolution, so a second snapshot in
    the same second gets a "-1" suffix — and "-1.db" sorts BEFORE ".db",
    because "-" is 0x2D and "." is 0x2E. Sorting by name therefore treated the
    newest file as the oldest and pruned it immediately: a backup system that
    silently eats its own newest snapshot, which is worse than having none
    because you would believe you were covered.
    """
    # Both names: snapshots taken before compression are still on the disk of
    # every install that has been running, and they still have to be listed,
    # downloaded and eventually pruned.
    paths = (glob.glob(os.path.join(BACKUP_DIR, "outlier-*" + SUFFIX))
             + glob.glob(os.path.join(BACKUP_DIR, "outlier-*.db")))
    return sorted(set(paths), key=lambda p: os.path.getmtime(p))


def prune(keep=KEEP, budget=BUDGET_BYTES):
    """Keep the newest snapshots, within both limits.

    Count first, then bytes. "Seven" says nothing about size, and a database
    that has grown tenfold makes seven copies the same disk problem again — so
    whichever limit bites first decides.
    """
    try:
        existing = _by_age()
        doomed = list(existing[:-keep] if keep > 0 else existing)
        surviving = existing[len(doomed):]

        if budget:
            sizes = []
            for path in surviving:
                try:
                    sizes.append((path, os.path.getsize(path)))
                except OSError:
                    continue
            total = sum(size for _path, size in sizes)
            # Oldest first, and never the newest one: a retention rule that can
            # delete the only current snapshot is worse than no rule, because
            # you would believe you were covered.
            for path, size in sizes[:-1]:
                if total <= budget:
                    break
                doomed.append(path)
                total -= size

        for path in doomed:
            _remove(path)
        if doomed:
            log.info("pruned %d old snapshot(s)", len(doomed))
    except OSError as exc:
        log.warning("could not prune backups: %s", exc)


def listing():
    """Newest first, for the admin page. Never raises."""
    try:
        paths = list(reversed(_by_age()))      # newest first, by mtime
    except OSError:
        return []
    out = []
    for path in paths:
        try:
            out.append({
                "name": os.path.basename(path),
                "bytes": os.path.getsize(path),
                "modified": time.strftime("%Y-%m-%d %H:%M UTC",
                                          time.gmtime(os.path.getmtime(path))),
            })
        except OSError:
            continue
    return out


def latest():
    """Path of the newest snapshot, or None."""
    paths = _by_age()
    return paths[-1] if paths else None


def s3_config():
    """Off-site target, or None when it is not configured.

    Cloudflare R2 and other S3-compatible stores use the same four values.
    Nothing here has a default credential. An empty value is the same as
    unset. The region defaults to "auto", which is what R2 expects.
    """
    bucket = os.environ.get("BACKUP_S3_BUCKET", "").strip()
    endpoint = os.environ.get("BACKUP_S3_ENDPOINT", "").strip().rstrip("/")
    key_id = os.environ.get("BACKUP_S3_ACCESS_KEY_ID", "").strip()
    secret = os.environ.get("BACKUP_S3_SECRET_ACCESS_KEY", "").strip()
    if not (bucket and endpoint and key_id and secret):
        return None
    return {
        "bucket": bucket,
        "endpoint": endpoint,
        "key_id": key_id,
        "secret": secret,
        "region": os.environ.get("BACKUP_S3_REGION", "").strip() or "auto",
    }


def _sign(key, message):
    if isinstance(key, str):
        key = key.encode("utf-8")
    if isinstance(message, str):
        message = message.encode("utf-8")
    return hmac.new(key, message, hashlib.sha256).digest()


def _signing_key(secret, day, region):
    key = _sign("AWS4" + secret, day)
    key = _sign(key, region)
    key = _sign(key, "s3")
    return _sign(key, "aws4_request")


def _put_object(cfg, object_key, data, now=None, connection_class=None):
    """PUT one object. Raises on a non-2xx response. Returns the status."""
    import http.client

    parsed = urlparse(cfg["endpoint"])
    if parsed.scheme not in ("https", "http") or not parsed.hostname:
        raise ValueError("BACKUP_S3_ENDPOINT must be an http(s) URL")
    host = parsed.hostname
    if parsed.port:
        host = "%s:%s" % (parsed.hostname, parsed.port)
    parts = [cfg["bucket"]] + [part for part in object_key.split("/") if part]
    path = "/" + "/".join(quote(part, safe="") for part in parts)
    payload_hash = hashlib.sha256(data).hexdigest()
    moment = now or datetime.now(timezone.utc)
    amz_date = moment.strftime("%Y%m%dT%H%M%SZ")
    day = moment.strftime("%Y%m%d")
    headers = {
        "host": host,
        "x-amz-content-sha256": payload_hash,
        "x-amz-date": amz_date,
    }
    signed_names = ";".join(sorted(headers))
    canonical_headers = "".join(
        "%s:%s\n" % (name, headers[name]) for name in sorted(headers))
    canonical = "\n".join((
        "PUT", path, "", canonical_headers, signed_names, payload_hash))
    scope = "%s/%s/s3/aws4_request" % (day, cfg["region"])
    to_sign = "\n".join((
        "AWS4-HMAC-SHA256", amz_date, scope,
        hashlib.sha256(canonical.encode("utf-8")).hexdigest()))
    signature = hmac.new(
        _signing_key(cfg["secret"], day, cfg["region"]),
        to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
    authorization = (
        "AWS4-HMAC-SHA256 Credential=%s/%s, SignedHeaders=%s, Signature=%s"
        % (cfg["key_id"], scope, signed_names, signature))
    header_out = {
        "Host": host,
        "x-amz-content-sha256": payload_hash,
        "x-amz-date": amz_date,
        "Authorization": authorization,
        "Content-Length": str(len(data)),
    }
    cls = connection_class
    if cls is None:
        cls = (http.client.HTTPSConnection if parsed.scheme == "https"
               else http.client.HTTPConnection)
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    conn = cls(parsed.hostname, port, timeout=60)
    try:
        conn.request("PUT", path, body=data, headers=header_out)
        response = conn.getresponse()
        status = response.status
        response.read()
    finally:
        conn.close()
    if status < 200 or status >= 300:
        raise RuntimeError("off-site store answered %s" % status)
    return status


def maybe_upload(path):
    """Copy a finished snapshot off this disk, when that is configured.

    Returns True when the upload succeeded. When the settings are absent the
    snapshot stays where it is and a warning is logged. The secret is never
    logged.
    """
    cfg = s3_config()
    if cfg is None:
        log.warning(
            "off-site backup is not configured (BACKUP_S3_BUCKET, "
            "BACKUP_S3_ENDPOINT, BACKUP_S3_ACCESS_KEY_ID, "
            "BACKUP_S3_SECRET_ACCESS_KEY). The snapshot stays on this disk.")
        return False
    if not path or not os.path.exists(path):
        log.warning("off-site upload skipped, snapshot file is missing")
        return False
    try:
        with open(path, "rb") as handle:
            data = handle.read()
        _put_object(cfg, "backups/" + os.path.basename(path), data)
    except Exception as exc:                  # noqa: BLE001
        log.warning("off-site upload failed: %s", exc)
        return False
    log.info("off-site backup stored: %s", os.path.basename(path))
    return True


def restore_to(path, dest):
    """Write a snapshot out as a plain database file. Returns (path, error).

    Snapshots are gzipped, so "download it and put it back" needs one step in
    between. This is that step, and it is also what proves a snapshot is a
    real database rather than a file of the right size — which is the only
    property of a backup that matters.
    """
    try:
        if path.endswith(SUFFIX):
            with gzip.open(path, "rb") as gz, open(dest, "wb") as out:
                shutil.copyfileobj(gz, out, length=1024 * 1024)
        else:
            shutil.copyfile(path, dest)
    except Exception as exc:                  # noqa: BLE001
        return None, "Could not expand that snapshot: %s" % exc
    return dest, None


def path_for(name):
    """Resolve a snapshot by name, or None.

    Rejects anything that is not a plain file inside BACKUP_DIR. The name
    arrives from a query string, and 'the admin page asked for it' is not a
    reason to let a request read whatever it likes off the disk.
    """
    if not name or "/" in name or "\\" in name or name.startswith("."):
        return None
    candidate = os.path.abspath(os.path.join(BACKUP_DIR, name))
    if os.path.dirname(candidate) != os.path.abspath(BACKUP_DIR):
        return None
    return candidate if os.path.isfile(candidate) else None
