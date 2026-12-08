"""Zero-overhead security activity monitor for ops_kit.

Uses RAM cache (django.core.cache) for sliding counters and cooldowns so normal
requests perform zero database writes. Writes AuditLog + sends notify_kit
alerts to staff users only when thresholds are exceeded.
"""
from __future__ import annotations

import logging

from django.contrib.auth import get_user_model
from django.contrib.auth.signals import user_logged_in, user_login_failed
from django.core.cache import cache
from django.db.models.signals import post_save, pre_save

logger = logging.getLogger(__name__)

# Thresholds & windows (seconds)
LOGIN_FAIL_WINDOW = 900          # 15 min
LOGIN_FAIL_THRESHOLD = 5         # >= 5 failed logins per IP -> alert
SCANNER_WINDOW = 600             # 10 min
SCANNER_THRESHOLD = 5            # >= 5 exploit-path 404s per IP -> alert
FORBIDDEN_WINDOW = 300           # 5 min
FORBIDDEN_THRESHOLD = 10         # >= 10 403s per IP -> alert
ALERT_COOLDOWN = 1800            # 30 min cooldown per (kind, key)

SCANNER_PATH_HINTS = (
    "/.env",
    "/wp-login",
    "/wp-admin",
    "/wp-includes",
    "/wp-content",
    "/xmlrpc.php",
    "/.git/",
    "/phpmyadmin",
    "/pma/",
    "/phpinfo",
    "/cgi-bin/",
    "/vendor/phpunit",
    "/actuator",
    "/boaform",
    "/HNAP1",
    "/shell",
    ".php",
)


def _client_ip(request) -> str:
    if request is None:
        return ""
    try:
        xff = request.META.get("HTTP_X_FORWARDED_FOR", "")
        if xff:
            return xff.split(",")[0].strip()[:45]
        return (request.META.get("REMOTE_ADDR", "") or "").strip()[:45]
    except Exception:
        return ""


def _cache_incr_window(key: str, window: int) -> int:
    try:
        if cache.add(key, 1, timeout=window):
            return 1
        try:
            return int(cache.incr(key))
        except Exception:
            cur = int(cache.get(key) or 0) + 1
            cache.set(key, cur, timeout=window)
            return cur
    except Exception:
        return 0


def _cooldown_active(kind: str, scope: str) -> bool:
    ckey = f"ops_sec:cd:{kind}:{scope}"
    try:
        if cache.get(ckey):
            return True
        cache.set(ckey, 1, timeout=ALERT_COOLDOWN)
        return False
    except Exception:
        return False


def _notify_security_admins(title: str, message: str, level: str = "warning", superusers_only: bool = False):
    try:
        from notify_kit.services import send_notification
    except Exception:
        return
    try:
        User = get_user_model()
        qs = User.objects.filter(is_active=True, is_superuser=True) if superusers_only else User.objects.filter(is_active=True, is_staff=True)
        for u in qs:
            try:
                send_notification(
                    user=u,
                    title=title[:140],
                    message=message[:500],
                    level=level,
                    link="/ops/audit/?filter=security",
                    topic="ops.security_alert",
                )
            except Exception:
                pass
    except Exception:
        pass


def _record_security_event(action: str, target: str, details: str, ip: str = "", user=None, request=None, alert_title: str = "", alert_level: str = "warning", superusers_only: bool = False):
    try:
        from .models import AuditLog
        resolved_ip = ip or _client_ip(request)
        AuditLog.objects.create(
            user=user if getattr(user, "is_authenticated", False) else None,
            action=action[:80],
            target=target[:160],
            details=details[:1000],
            ip_address=resolved_ip[:45],
        )
    except Exception as exc:
        logger.debug("ops_sec AuditLog write failed: %s", exc)
    if alert_title:
        _notify_security_admins(alert_title, details, level=alert_level, superusers_only=superusers_only)


def _on_login_failed(sender, credentials, request=None, **kwargs):
    ip = _client_ip(request) or "unknown"
    uname = str((credentials or {}).get("username") or "").strip()[:80]
    cnt = _cache_incr_window(f"ops_sec:lf:{ip}", LOGIN_FAIL_WINDOW)
    if cnt >= LOGIN_FAIL_THRESHOLD and not _cooldown_active("login_bf", ip):
        details = f"{cnt} fehlgeschlagene Logins in 15 Min. von IP {ip}" + (f" (zuletzt Benutzer „{uname}“)" if uname else "")
        _record_security_event(
            action="SECURITY_LOGIN_BRUTEFORCE",
            target=uname or ip,
            details=details,
            ip=ip,
            request=request,
            alert_title="Verdächtige Login-Versuche erkannt",
            alert_level="danger" if cnt >= 10 else "warning",
        )


def _on_user_logged_in(sender, request, user, **kwargs):
    if not user or not (getattr(user, "is_staff", False) or getattr(user, "is_superuser", False)):
        return
    ip = _client_ip(request)
    if not ip:
        return
    cache_key = f"ops_sec:admin_ip:{user.pk}"
    try:
        last_ip = cache.get(cache_key)
    except Exception:
        last_ip = None
    if not last_ip:
        # Check last known login IP in AuditLog once so restarts don't cause false alarms
        try:
            from .models import AuditLog
            prev = (
                AuditLog.objects.filter(user=user, action__in=("SECURITY_ADMIN_LOGIN", "SECURITY_ADMIN_NEW_IP"))
                .exclude(ip_address="")
                .values_list("ip_address", flat=True)
                .first()
            )
            last_ip = prev or ""
        except Exception:
            last_ip = ""
    try:
        cache.set(cache_key, ip, timeout=86400 * 14)
    except Exception:
        pass
    if last_ip and last_ip != ip and not _cooldown_active("admin_new_ip", f"{user.pk}:{ip}"):
        details = f"Admin-Login „{user.username}“ von neuer IP {ip} (vorher: {last_ip})"
        _record_security_event(
            action="SECURITY_ADMIN_NEW_IP",
            target=user.username,
            details=details,
            ip=ip,
            user=user,
            request=request,
            alert_title=f"Admin-Login von neuer IP ({user.username})",
            alert_level="info",
        )
    elif not last_ip:
        # Record baseline IP silently (no alert)
        _record_security_event(
            action="SECURITY_ADMIN_LOGIN",
            target=user.username,
            details=f"Erster erfasster Admin-Login von IP {ip}",
            ip=ip,
            user=user,
            request=request,
        )


def _on_user_pre_save(sender, instance, **kwargs):
    if not instance.pk:
        instance._ops_prev_staff = False
        instance._ops_prev_super = False
        return
    try:
        prev = sender.objects.filter(pk=instance.pk).values("is_staff", "is_superuser").first()
        instance._ops_prev_staff = bool(prev and prev["is_staff"])
        instance._ops_prev_super = bool(prev and prev["is_superuser"])
    except Exception:
        instance._ops_prev_staff = True
        instance._ops_prev_super = True


def _on_user_post_save(sender, instance, created, **kwargs):
    prev_staff = getattr(instance, "_ops_prev_staff", False)
    prev_super = getattr(instance, "_ops_prev_super", False)
    now_staff = bool(getattr(instance, "is_staff", False))
    now_super = bool(getattr(instance, "is_superuser", False))
    if created and not (now_staff or now_super):
        return
    if (now_staff and not prev_staff) or (now_super and not prev_super):
        role = "Superuser" if now_super else "Staff/Admin"
        details = f"Benutzer „{instance.username}“ erhielt erweiterte Rechte ({role})."
        _record_security_event(
            action="SECURITY_PRIVILEGE_ESCALATION",
            target=instance.username,
            details=details,
            alert_title=f"Admin-Rechte vergeben: {instance.username}",
            alert_level="warning",
            superusers_only=True,
        )


_SIGNALS_CONNECTED = False


def connect_security_signals():
    global _SIGNALS_CONNECTED
    if _SIGNALS_CONNECTED:
        return
    _SIGNALS_CONNECTED = True
    user_login_failed.connect(_on_login_failed, dispatch_uid="ops_kit_sec_login_failed")
    user_logged_in.connect(_on_user_logged_in, dispatch_uid="ops_kit_sec_user_logged_in")
    try:
        User = get_user_model()
        pre_save.connect(_on_user_pre_save, sender=User, dispatch_uid="ops_kit_sec_user_pre_save")
        post_save.connect(_on_user_post_save, sender=User, dispatch_uid="ops_kit_sec_user_post_save")
    except Exception:
        pass


class SecurityMonitorMiddleware:
    """Ultra-lightweight response inspector for 403/404 exploit-scanner bursts.

    Normal 200/302 responses incur a single integer comparison (<0.01ms, 0 DB queries).
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        status = getattr(response, "status_code", 200)
        if status not in (403, 404):
            return response

        ip = _client_ip(request)
        if not ip:
            return response

        if status == 404:
            path_l = (getattr(request, "path", "") or "").lower()
            if any(h in path_l for h in SCANNER_PATH_HINTS):
                cnt = _cache_incr_window(f"ops_sec:scan:{ip}", SCANNER_WINDOW)
                if cnt >= SCANNER_THRESHOLD and not _cooldown_active("scanner", ip):
                    details = f"Bot-/Exploit-Scanner von IP {ip}: {cnt} verdächtige 404-Anfragen in 10 Min. (zuletzt {request.path[:120]})"
                    _record_security_event(
                        action="SECURITY_SCANNER_PROBE",
                        target=request.path[:160],
                        details=details,
                        ip=ip,
                        request=request,
                        alert_title=f"Exploit-Scanner erkannt ({ip})",
                        alert_level="info",
                    )
        elif status == 403:
            cnt = _cache_incr_window(f"ops_sec:403:{ip}", FORBIDDEN_WINDOW)
            if cnt >= FORBIDDEN_THRESHOLD and not _cooldown_active("403_spike", ip):
                details = f"{cnt} abgelehnte 403-Anfragen in 5 Min. von IP {ip} (zuletzt {request.path[:120]})"
                _record_security_event(
                    action="SECURITY_FORBIDDEN_SPIKE",
                    target=request.path[:160],
                    details=details,
                    ip=ip,
                    request=request,
                    alert_title=f"Gehäufte 403-Zugriffe ({ip})",
                    alert_level="warning",
                )
        return response
