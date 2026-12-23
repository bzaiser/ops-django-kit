from datetime import timedelta
import json
import os
from pathlib import Path
import re
import time

from django.apps import apps
from django.conf import settings
from django.db import connection
from django.db.models import FileField, JSONField, TextField
from django.utils import timezone


GRACE_PERIOD_SECONDS = 24 * 60 * 60
EXCLUDED_TOP_DIRS = {"backups", "tmp", "__pycache__"}
NOTIFICATION_RETENTION_DAYS = 90


def _normalize_rel(path_str: str) -> str:
    return (path_str or "").strip().lstrip("/").replace("\\", "/")


def _collect_referenced_media_paths() -> set[str]:
    """Collect all relative MEDIA_ROOT paths referenced by DB FileFields, MediaAsset variants, or rich text/JSON."""
    referenced: set[str] = set()
    media_url = (getattr(settings, "MEDIA_URL", "/media/") or "/media/").strip()
    if not media_url.startswith("/"):
        media_url = "/" + media_url
    if not media_url.endswith("/"):
        media_url += "/"
    media_re = re.compile(re.escape(media_url) + r"([^\s\"'<>?#)]+)", re.IGNORECASE)

    for model in apps.get_models():
        file_fields = [f.name for f in model._meta.get_fields() if isinstance(f, FileField)]
        text_fields = [
            f.name
            for f in model._meta.get_fields()
            if isinstance(f, (TextField, JSONField)) and not isinstance(f, FileField)
        ]
        if not file_fields and not text_fields:
            continue

        cols = list(dict.fromkeys(file_fields + text_fields))
        try:
            rows = model._default_manager.values_list(*cols).iterator(chunk_size=500)
            for row in rows:
                for idx, val in enumerate(row):
                    if not val:
                        continue
                    col_name = cols[idx]
                    if col_name in file_fields:
                        referenced.add(_normalize_rel(str(val)))
                    else:
                        text_val = val if isinstance(val, str) else json.dumps(val, ensure_ascii=False)
                        if media_url in text_val or "/media/" in text_val:
                            for m in media_re.findall(text_val):
                                referenced.add(_normalize_rel(m))
                            if media_url != "/media/":
                                for m in re.findall(r"/media/([^\s\"'<>?#)]+)", text_val):
                                    referenced.add(_normalize_rel(m))
        except Exception:
            continue

    # Explicitly protect MediaAsset.variants_json paths (may store relative paths without /media/ prefix)
    if apps.is_installed("design_studio"):
        try:
            MediaAsset = apps.get_model("design_studio", "MediaAsset")
            for variants in MediaAsset.objects.values_list("variants_json", flat=True).iterator(chunk_size=500):
                if not isinstance(variants, dict):
                    continue
                for v in variants.values():
                    if isinstance(v, dict) and v.get("path"):
                        referenced.add(_normalize_rel(str(v["path"])))
                    elif isinstance(v, str):
                        referenced.add(_normalize_rel(v))
        except Exception:
            pass

    referenced.discard("")
    return referenced


def scan_orphan_media(grace_seconds: int = GRACE_PERIOD_SECONDS) -> tuple[list[dict], int]:
    """Return (list of orphan media dicts, total bytes) inside MEDIA_ROOT."""
    media_root_raw = getattr(settings, "MEDIA_ROOT", "")
    if not media_root_raw:
        return [], 0
    media_root = Path(media_root_raw).resolve()
    if not media_root.is_dir():
        return [], 0

    referenced = _collect_referenced_media_paths()
    now_ts = time.time()
    orphans: list[dict] = []
    total_bytes = 0

    for root, dirs, files in os.walk(media_root):
        rel_root = Path(root).resolve().relative_to(media_root)
        if rel_root == Path("."):
            dirs[:] = [d for d in dirs if d not in EXCLUDED_TOP_DIRS and not d.startswith(".")]
        else:
            dirs[:] = [d for d in dirs if not d.startswith(".")]

        for fname in files:
            if fname.startswith("."):
                continue
            fpath = Path(root) / fname
            try:
                st = fpath.stat()
            except OSError:
                continue
            if grace_seconds > 0 and (now_ts - st.st_mtime) < grace_seconds:
                continue
            rel_path = _normalize_rel(str(fpath.resolve().relative_to(media_root)))
            if rel_path in referenced:
                continue
            orphans.append({
                "rel_path": rel_path,
                "size_bytes": int(st.st_size),
                "mtime": timezone.datetime.fromtimestamp(st.st_mtime, tz=timezone.get_current_timezone()).strftime("%d.%m.%Y %H:%M"),
            })
            total_bytes += int(st.st_size)

    orphans.sort(key=lambda x: x["size_bytes"], reverse=True)
    return orphans, total_bytes


def _get_sqlite_db_info() -> tuple[bool, int]:
    db_cfg = (getattr(settings, "DATABASES", {}) or {}).get("default", {})
    engine = str(db_cfg.get("ENGINE", ""))
    if "sqlite3" not in engine:
        return False, 0
    name = str(db_cfg.get("NAME", ""))
    if not name or name == ":memory:":
        return True, 0
    p = Path(name)
    total = 0
    for cand in (p, Path(str(p) + "-wal"), Path(str(p) + "-shm")):
        if cand.is_file():
            try:
                total += cand.stat().st_size
            except OSError:
                pass
    return True, total


def scan_garbage(grace_seconds: int = GRACE_PERIOD_SECONDS) -> dict:
    """Read-only scan of orphan media, expired sessions, old read notifications, and DB size."""
    orphans, orphan_bytes = scan_orphan_media(grace_seconds=grace_seconds)

    expired_sessions = 0
    if apps.is_installed("django.contrib.sessions"):
        try:
            Session = apps.get_model("sessions", "Session")
            expired_sessions = Session.objects.filter(expire_date__lt=timezone.now()).count()
        except Exception:
            expired_sessions = 0

    old_notifications = 0
    if apps.is_installed("notify_kit"):
        try:
            Notification = apps.get_model("notify_kit", "Notification")
            cutoff = timezone.now() - timedelta(days=NOTIFICATION_RETENTION_DAYS)
            old_notifications = Notification.objects.filter(is_read=True, created_at__lt=cutoff).count()
        except Exception:
            old_notifications = 0

    is_sqlite, db_bytes = _get_sqlite_db_info()
    return {
        "ok": True,
        "orphan_media": {
            "count": len(orphans),
            "total_bytes": orphan_bytes,
            "items": orphans[:200],
            "truncated": len(orphans) > 200,
        },
        "expired_sessions": expired_sessions,
        "old_read_notifications": old_notifications,
        "is_sqlite": is_sqlite,
        "db_size_bytes": db_bytes,
        "grace_hours": max(0, int(grace_seconds // 3600)),
    }


def run_cleanup(
    categories: list[str] | set[str],
    selected_files: list[str] | None = None,
    grace_seconds: int = GRACE_PERIOD_SECONDS,
) -> dict:
    """Delete confirmed garbage categories safely and return deleted counts & freed bytes."""
    cats = set(categories or [])
    result = {
        "deleted_media": 0,
        "freed_media_bytes": 0,
        "deleted_sessions": 0,
        "deleted_notifications": 0,
        "vacuum_ran": False,
        "db_saved_bytes": 0,
    }

    if "orphan_media" in cats:
        media_root_raw = getattr(settings, "MEDIA_ROOT", "")
        if media_root_raw:
            media_root = Path(media_root_raw).resolve()
            orphans, _ = scan_orphan_media(grace_seconds=grace_seconds)
            allowed_map = {item["rel_path"]: item["size_bytes"] for item in orphans}
            targets = (
                [_normalize_rel(f) for f in selected_files]
                if selected_files is not None
                else list(allowed_map.keys())
            )
            for rel_path in targets:
                if rel_path not in allowed_map:
                    continue
                target_path = (media_root / rel_path).resolve()
                if media_root not in target_path.parents or not target_path.is_file():
                    continue
                try:
                    sz = target_path.stat().st_size
                    target_path.unlink()
                    result["deleted_media"] += 1
                    result["freed_media_bytes"] += int(sz)
                except OSError:
                    continue
            # Remove empty subdirectories inside MEDIA_ROOT (excluding top-level system dirs)
            for root, dirs, files in os.walk(media_root, topdown=False):
                rp = Path(root).resolve()
                if rp == media_root:
                    continue
                try:
                    rel_top = rp.relative_to(media_root).parts[0]
                    if rel_top in EXCLUDED_TOP_DIRS:
                        continue
                    if not any(rp.iterdir()):
                        rp.rmdir()
                except OSError:
                    pass

    if "expired_sessions" in cats and apps.is_installed("django.contrib.sessions"):
        try:
            Session = apps.get_model("sessions", "Session")
            deleted_count, _ = Session.objects.filter(expire_date__lt=timezone.now()).delete()
            result["deleted_sessions"] = int(deleted_count)
        except Exception:
            pass

    if "old_read_notifications" in cats and apps.is_installed("notify_kit"):
        try:
            Notification = apps.get_model("notify_kit", "Notification")
            cutoff = timezone.now() - timedelta(days=NOTIFICATION_RETENTION_DAYS)
            deleted_count, _ = Notification.objects.filter(is_read=True, created_at__lt=cutoff).delete()
            result["deleted_notifications"] = int(deleted_count)
        except Exception:
            pass

    if "sqlite_vacuum" in cats:
        is_sqlite, before_bytes = _get_sqlite_db_info()
        if is_sqlite:
            try:
                with connection.cursor() as cur:
                    cur.execute("PRAGMA wal_checkpoint(TRUNCATE);")
                    cur.execute("VACUUM;")
                    cur.execute("ANALYZE;")
                _, after_bytes = _get_sqlite_db_info()
                result["vacuum_ran"] = True
                result["db_saved_bytes"] = max(0, before_bytes - after_bytes)
            except Exception:
                pass

    return result
