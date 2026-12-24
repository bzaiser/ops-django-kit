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
    csrf_origins = list(getattr(settings, "CSRF_TRUSTED_ORIGINS", []) or [])
    email_host = (getattr(settings, "EMAIL_HOST", "") or "").strip()
    debug_off = not bool(getattr(settings, "DEBUG", False))

    secret_key = str(getattr(settings, "SECRET_KEY", "") or "")
    secret_ok = (
        len(secret_key) >= 32
        and secret_key != "dev-insecure-key"
        and not secret_key.startswith("django-insecure-")
    )

    proxy_ssl = getattr(settings, "SECURE_PROXY_SSL_HEADER", None)
    use_xfh = bool(getattr(settings, "USE_X_FORWARDED_HOST", False))
    proxy_ok = (
        isinstance(proxy_ssl, (tuple, list))
        and len(proxy_ssl) == 2
        and str(proxy_ssl[0]) == "HTTP_X_FORWARDED_PROTO"
        and str(proxy_ssl[1]).lower() == "https"
        and use_xfh
    )

    csrf_https_origins = [o for o in csrf_origins if str(o).startswith("https://")]
    csrf_origins_ok = bool(csrf_https_origins) if debug_off else True

    sess_sec = bool(getattr(settings, "SESSION_COOKIE_SECURE", False))
    csrf_sec = bool(getattr(settings, "CSRF_COOKIE_SECURE", False))
    sess_http = bool(getattr(settings, "SESSION_COOKIE_HTTPONLY", True))
    samesite = str(getattr(settings, "SESSION_COOKIE_SAMESITE", "") or "")
    cookies_secure = sess_sec and csrf_sec and sess_http and samesite in ("Lax", "Strict")

    nosniff = bool(getattr(settings, "SECURE_CONTENT_TYPE_NOSNIFF", True))
    xfo = str(getattr(settings, "X_FRAME_OPTIONS", "") or "").upper()
    ref_pol = str(getattr(settings, "SECURE_REFERRER_POLICY", "") or "")
    hsts_sec = int(getattr(settings, "SECURE_HSTS_SECONDS", 0) or 0)
    headers_ok = nosniff and xfo in ("DENY", "SAMEORIGIN") and bool(ref_pol)

    max_data = getattr(settings, "DATA_UPLOAD_MAX_MEMORY_SIZE", None)
    max_file = getattr(settings, "FILE_UPLOAD_MAX_MEMORY_SIZE", None)
    upload_limit_ok = (
        isinstance(max_data, int)
        and 0 < max_data <= 25 * 1024 * 1024
        and isinstance(max_file, int)
        and 0 < max_file <= 25 * 1024 * 1024
    )
    upload_detail = (
        f"Request max. {round(max_data / (1024 * 1024), 1)} MB · Datei-RAM max. {round(max_file / (1024 * 1024), 1)} MB"
        if isinstance(max_data, int) and isinstance(max_file, int)
        else "Unbegrenzt oder nicht gesetzt (DoS-Schutz empfohlen)"
    )

    is_non_root = None
    uid_val = None
    if hasattr(os, "geteuid"):
        try:
            uid_val = os.geteuid()
            is_non_root = uid_val != 0
        except OSError:
            pass

    checks = [
        {
            "key": "secret_key",
            "label": "SECRET_KEY stark",
            "ok": secret_ok,
            "level": "ok" if secret_ok else "warning",
            "detail": f"Gesetzt ({len(secret_key)} Zeichen)" if secret_ok else "Unsicherer Standard- oder Kurz-Key (DJANGO_SECRET_KEY in .env setzen)",
        },
        {
            "key": "debug",
            "label": "DEBUG=False (Produktivmodus)",
            "ok": debug_off,
            "level": "ok" if debug_off else "warning",
            "detail": "Aktiv" if debug_off else "DEBUG=True aktiv (im Produktivbetrieb deaktivieren)",
        },
        {
            "key": "hosts",
            "label": "ALLOWED_HOSTS eingeschränkt",
            "ok": bool(allowed_hosts) and "*" not in allowed_hosts,
            "level": "ok" if (bool(allowed_hosts) and "*" not in allowed_hosts) else "warning",
            "detail": ", ".join(allowed_hosts[:4]) if allowed_hosts else "Nicht gesetzt",
        },
        {
            "key": "proxy",
            "label": "Reverse-Proxy & HTTPS",
            "ok": proxy_ok,
            "level": "ok" if proxy_ok else "warning",
            "detail": (
                "SECURE_PROXY_SSL_HEADER + USE_X_FORWARDED_HOST aktiv (tatsächliche Host-Firewall & Docker-Port-Bindung separat prüfen)"
                if proxy_ok
                else "Für Caddy/Nginx/Traefik SECURE_PROXY_SSL_HEADER & USE_X_FORWARDED_HOST=True setzen"
            ),
        },
        {
            "key": "host_ports",
            "label": "Docker-Port / Firewall (Host)",
            "ok": False,
            "level": "info",
            "detail": "Aus dem Container nicht prüfbar: auf dem Host per 'docker ps' / 'ss -tulpn' prüfen (BIND_HOST=127.0.0.1 hinter Reverse Proxy empfohlen).",
        },
        {
            "key": "csrf_origins",
            "label": "CSRF_TRUSTED_ORIGINS",
            "ok": csrf_origins_ok,
            "level": "ok" if csrf_origins_ok else "warning",
            "detail": ", ".join(csrf_https_origins[:3]) if csrf_https_origins else ("Im Dev-Modus optional" if not debug_off else "Keine https://-Origin in CSRF_TRUSTED_ORIGINS gesetzt"),
        },
        {
            "key": "cookies",
            "label": "Cookie-Härtung (Secure/HttpOnly)",
            "ok": cookies_secure,
            "level": "ok" if cookies_secure else "warning",
            "detail": f"Secure={sess_sec and csrf_sec}, HttpOnly={sess_http}, SameSite={samesite or '—'}",
        },
        {
            "key": "headers",
            "label": "Security-Header",
            "ok": headers_ok,
            "level": "ok" if headers_ok else "warning",
            "detail": f"nosniff={nosniff}, X-Frame={xfo or '—'}, Referrer={ref_pol or '—'}" + (f", HSTS={hsts_sec}s" if hsts_sec else " (HSTS ggf. am Reverse-Proxy)"),
        },
        {
            "key": "upload_limit",
            "label": "Upload-Limit (DoS-Schutz)",
            "ok": upload_limit_ok,
            "level": "ok" if upload_limit_ok else "warning",
            "detail": upload_detail,
        },
        {
            "key": "backup",
            "label": "Backup-Aktualität (≤ 7 Tage)",
            "ok": backup_ok,
            "level": "ok" if backup_ok else "warning",
            "detail": (
                f"Vor {backup_age_days} Tag(en)" if backup_age_days is not None else "Noch kein Backup erstellt"
            ),
        },
        {
            "key": "smtp",
            "label": "E-Mail-Server (SMTP)",
            "ok": bool(email_host),
            "level": "ok" if bool(email_host) else "warning",
            "detail": email_host or "Kein EMAIL_HOST konfiguriert",
        },
    ]
    if is_non_root is not None:
        checks.append({
            "key": "non_root",
            "label": f"Non-Root (UID {uid_val})" if is_non_root else "Container läuft als root",
            "ok": is_non_root,
            "level": "ok" if is_non_root else "info",
            "detail": (
                "Container läuft ohne Root-Rechte (optimal für vServer)"
                if is_non_root
                else "Läuft mit UID 0 (auf NAS üblich; auf vServer Non-Root via user: 1000:1000 empfohlen)"
            ),
        })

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
