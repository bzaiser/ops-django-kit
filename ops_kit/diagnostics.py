import os
from pathlib import Path
import platform
import shutil

import django
from django.conf import settings
from django.core.mail import send_mail
from django.utils import timezone

from .backup_service import resolve_backup_dir
from .models import UpdateSettings


def _dir_size_bytes(path_str: str) -> int:
    if not path_str:
        return 0
    root = Path(path_str)
    if not root.is_dir():
        return 0
    total = 0
    for dirpath, _dirnames, filenames in os.walk(root):
        for fn in filenames:
            try:
                total += (Path(dirpath) / fn).stat().st_size
            except OSError:
                continue
    return total


def _read_linux_meminfo() -> dict | None:
    meminfo = Path("/proc/meminfo")
    if not meminfo.is_file():
        return None
    try:
        vals: dict[str, int] = {}
        for line in meminfo.read_text(encoding="utf-8", errors="ignore").splitlines():
            if ":" not in line:
                continue
            k, rest = line.split(":", 1)
            parts = rest.strip().split()
            if parts and parts[0].isdigit():
                vals[k.strip()] = int(parts[0]) * 1024
        total = vals.get("MemTotal", 0)
        avail = vals.get("MemAvailable", vals.get("MemFree", 0))
        if total <= 0:
            return None
        used = max(0, total - avail)
        pct = round((used / total) * 100, 1)
        return {
            "total_bytes": total,
            "used_bytes": used,
            "free_bytes": avail,
            "percent": pct,
            "level": "danger" if pct >= 90 else ("warning" if pct >= 80 else "ok"),
        }
    except Exception:
        return None


def _get_db_size_bytes() -> int:
    db_cfg = (getattr(settings, "DATABASES", {}) or {}).get("default", {})
    name = str(db_cfg.get("NAME", ""))
    if not name or name == ":memory:":
        return 0
    p = Path(name)
    total = 0
    for cand in (p, Path(str(p) + "-wal"), Path(str(p) + "-shm")):
        if cand.is_file():
            try:
                total += cand.stat().st_size
            except OSError:
                pass
    return total


def get_system_health() -> dict:
    """Collect disk, RAM, storage breakdown, and production security/maintenance checks."""
    data_dir = getattr(settings, "MEDIA_ROOT", "") or getattr(settings, "BASE_DIR", ".")
    disk_target = Path(str(data_dir))
    while not disk_target.exists() and disk_target != disk_target.parent:
        disk_target = disk_target.parent
    du = shutil.disk_usage(str(disk_target))
    disk_pct = round((du.used / du.total) * 100, 1) if du.total else 0.0

    cfg = UpdateSettings.get_solo()
    backup_dir = resolve_backup_dir(cfg.backup_path)
    media_bytes = _dir_size_bytes(str(getattr(settings, "MEDIA_ROOT", "") or ""))
    backup_bytes = _dir_size_bytes(str(backup_dir or ""))
    db_bytes = _get_db_size_bytes()

    last_backup = cfg.backup_last_run
    backup_age_days = None
    backup_ok = False
    if last_backup:
        backup_age_days = max(0, (timezone.now() - last_backup).days)
        backup_ok = backup_age_days <= 7

    allowed_hosts = list(getattr(settings, "ALLOWED_HOSTS", []) or [])
    email_host = (getattr(settings, "EMAIL_HOST", "") or "").strip()
    debug_off = not bool(getattr(settings, "DEBUG", False))
    cookies_secure = bool(
        getattr(settings, "SESSION_COOKIE_SECURE", False)
        and getattr(settings, "CSRF_COOKIE_SECURE", False)
    )

    checks = [
        {
            "key": "debug",
            "label": "DEBUG=False (Produktivmodus)",
            "ok": debug_off,
            "detail": "Aktiv" if debug_off else "DEBUG=True aktiv (im Produktivbetrieb deaktivieren)",
        },
        {
            "key": "cookies",
            "label": "HTTPS-Cookies (Session & CSRF)",
            "ok": cookies_secure,
            "detail": "Aktiv" if cookies_secure else "Nur über HTTPS im Produktivbetrieb aktiv",
        },
        {
            "key": "hosts",
            "label": "ALLOWED_HOSTS eingeschränkt",
            "ok": bool(allowed_hosts) and "*" not in allowed_hosts,
            "detail": ", ".join(allowed_hosts[:4]) if allowed_hosts else "Nicht gesetzt",
        },
        {
            "key": "backup",
            "label": "Backup-Aktualität (≤ 7 Tage)",
            "ok": backup_ok,
            "detail": (
                f"Vor {backup_age_days} Tag(en)" if backup_age_days is not None else "Noch kein Backup erstellt"
            ),
        },
        {
            "key": "smtp",
            "label": "E-Mail-Server (SMTP)",
            "ok": bool(email_host),
            "detail": email_host or "Kein EMAIL_HOST konfiguriert",
        },
    ]

    load_avg = None
    if hasattr(os, "getloadavg"):
        try:
            la = os.getloadavg()
            load_avg = [round(la[0], 2), round(la[1], 2), round(la[2], 2)]
        except OSError:
            load_avg = None

    return {
        "ok": True,
        "disk": {
            "total_bytes": du.total,
            "used_bytes": du.used,
            "free_bytes": du.free,
            "percent": disk_pct,
            "level": "danger" if disk_pct >= 90 else ("warning" if disk_pct >= 80 else "ok"),
        },
        "ram": _read_linux_meminfo(),
        "storage": {
            "db_bytes": db_bytes,
            "media_bytes": media_bytes,
            "backup_bytes": backup_bytes,
        },
        "checks": checks,
        "runtime": {
            "python": platform.python_version(),
            "django": django.get_version(),
            "os": f"{platform.system()} {platform.release()}",
            "load_avg": load_avg,
        },
    }


def send_diagnostic_test_email(to_email: str) -> tuple[bool, str]:
    target = (to_email or "").strip()
    if not target or "@" not in target:
        return False, "Bitte eine gültige Empfänger-E-Mail-Adresse eingeben."
    try:
        from_addr = (
            getattr(settings, "DEFAULT_FROM_EMAIL", "")
            or getattr(settings, "SERVER_EMAIL", "")
            or "noreply@localhost"
        )
        send_mail(
            subject="vServer Wartungstest – E-Mail-Versand funktioniert",
            message=(
                "Diese Test-E-Mail wurde direkt aus Einstellungen & Verwaltung → Datensicherung gesendet.\n"
                "Der SMTP-Versand Ihres Servers arbeitet korrekt."
            ),
            from_email=from_addr,
            recipient_list=[target],
            fail_silently=False,
        )
        return True, f"Test-E-Mail erfolgreich an {target} gesendet."
    except Exception as exc:
        return False, f"SMTP-Fehler: {exc}"
