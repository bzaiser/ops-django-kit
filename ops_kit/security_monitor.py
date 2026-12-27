"""Zero-overhead security activity monitor & login brute-force blocker for ops_kit.

Uses RAM cache (django.core.cache) for sliding counters, lockouts, and cooldowns
so normal requests perform zero database writes.
"""
from __future__ import annotations

import ipaddress
import logging
import os

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.signals import user_logged_in, user_login_failed
from django.core.cache import cache
from django.db.models.signals import post_save, pre_save
from django.http import HttpResponse

from .security_headers import apply_security_headers, ensure_csp_nonce, maybe_serve_security_txt

logger = logging.getLogger(__name__)

# Thresholds & windows (seconds)
LOGIN_FAIL_WINDOW = 900          # 15 min
LOGIN_FAIL_ALERT_THRESHOLD = 5   # >= 5 failed logins per IP -> alert
LOGIN_FAIL_LOCK_THRESHOLD = 8    # >= 8 failed logins per IP -> 15 min 429 lockout
LOGIN_LOCK_SECONDS = 900         # 15 min lockout duration
SCANNER_WINDOW = 600             # 10 min
SCANNER_THRESHOLD = 5            # >= 5 exploit-path 404s per IP -> AuditLog only
FORBIDDEN_WINDOW = 300           # 5 min
FORBIDDEN_THRESHOLD = 10         # >= 10 403s per IP -> alert
ALERT_COOLDOWN = 1800            # 30 min cooldown per (kind, key)

LOGIN_PATHS = (
    "/accounts/login/",
    "/admin/login/",
    "/login/",
)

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


def _trusted_proxy_count() -> int:
    raw = getattr(settings, "OPS_TRUSTED_PROXIES", None)
    if raw is None:
        raw = os.environ.get("OPS_TRUSTED_PROXIES", "1")
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return 1


def get_client_ip(request) -> str:
    """Resolve real client IP safely against X-Forwarded-For spoofing.

    - Uses CF-Connecting-IP when Cloudflare is in front.
    - Counts OPS_TRUSTED_PROXIES (default 1) from the RIGHT of X-Forwarded-For
      so an attacker cannot spoof the left-most entry.
    - Falls back to REMOTE_ADDR when OPS_TRUSTED_PROXIES == 0 or header absent.
    """
    if request is None:
        return ""
    try:
        meta = request.META or {}
        cf_ip = (meta.get("HTTP_CF_CONNECTING_IP") or "").strip()
        if cf_ip:
            return cf_ip[:45]
        num_proxies = _trusted_proxy_count()
        xff = (meta.get("HTTP_X_FORWARDED_FOR") or "").strip()
        if xff and num_proxies > 0:
            parts = [p.strip() for p in xff.split(",") if p.strip()]
            if parts:
                idx = max(0, len(parts) - num_proxies)
                return parts[idx][:45]
        return (meta.get("REMOTE_ADDR") or "").strip()[:45]
    except Exception:
        return ""


def _ip_subnet(ip: str) -> str:
    """Return /24 (IPv4) or /64 (IPv6) network prefix to avoid dynamic DSL/mobile false positives."""
    if not ip:
        return ""
    try:
        addr = ipaddress.ip_address(ip)
        prefix = 24 if addr.version == 4 else 64
        return str(ipaddress.ip_network(f"{addr}/{prefix}", strict=False))
    except ValueError:
        return ip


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


def _record_security_event(
    action: str,
    target: str,
    details: str,
    ip: str = "",
    user=None,
    request=None,
    alert_title: str = "",
    alert_level: str = "warning",
    superusers_only: bool = False,
):
    try:
        from .models import AuditLog
        resolved_ip = ip or get_client_ip(request)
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
    ip = get_client_ip(request) or "unknown"
    uname = str((credentials or {}).get("username") or "").strip()[:80]
    cnt = _cache_incr_window(f"ops_sec:lf:{ip}", LOGIN_FAIL_WINDOW)

    if cnt >= LOGIN_FAIL_LOCK_THRESHOLD and ip != "unknown":
        try:
            cache.set(f"ops_sec:lock:{ip}", 1, timeout=LOGIN_LOCK_SECONDS)
        except Exception:
            pass

    if cnt >= LOGIN_FAIL_ALERT_THRESHOLD and not _cooldown_active("login_bf", ip):
        locked_note = " — IP für 15 Min. gesperrt (HTTP 429)" if cnt >= LOGIN_FAIL_LOCK_THRESHOLD else ""
        details = (
            f"{cnt} fehlgeschlagene Logins in 15 Min. von IP {ip}"
            + (f" (zuletzt Benutzer „{uname}“)" if uname else "")
            + locked_note
        )
        _record_security_event(
            action="SECURITY_LOGIN_BRUTEFORCE",
            target=uname or ip,
            details=details,
            ip=ip,
            request=request,
            alert_title="Verdächtige Login-Versuche erkannt",
            alert_level="danger" if cnt >= LOGIN_FAIL_LOCK_THRESHOLD else "warning",
        )


def _on_user_logged_in(sender, request, user, **kwargs):
    ip = get_client_ip(request)
    if ip:
        try:
            cache.delete(f"ops_sec:lf:{ip}")
            cache.delete(f"ops_sec:lock:{ip}")
        except Exception:
            pass

    if not user or not (getattr(user, "is_staff", False) or getattr(user, "is_superuser", False)):
        return
    if not ip:
        return

    cur_net = _ip_subnet(ip)
    cache_key = f"ops_sec:admin_net:{user.pk}"
    try:
        last_net = cache.get(cache_key)
    except Exception:
        last_net = None
    if not last_net:
        try:
            from .models import AuditLog
            prev_ip = (
                AuditLog.objects.filter(user=user, action__in=("SECURITY_ADMIN_LOGIN", "SECURITY_ADMIN_NEW_IP"))
                .exclude(ip_address="")
                .values_list("ip_address", flat=True)
                .first()
            )
            last_net = _ip_subnet(prev_ip) if prev_ip else ""
        except Exception:
            last_net = ""
    try:
        cache.set(cache_key, cur_net, timeout=86400 * 14)
    except Exception:
        pass

    if last_net and last_net != cur_net and not _cooldown_active("admin_new_net", f"{user.pk}:{cur_net}"):
        # AuditLog only (no active email/push spam on legitimate travel/ISP changes)
        details = f"Admin-Login „{user.username}“ aus neuem Netz {cur_net} (IP {ip}, vorher: {last_net})"
        _record_security_event(
            action="SECURITY_ADMIN_NEW_IP",
            target=user.username,
            details=details,
            ip=ip,
            user=user,
            request=request,
        )
    elif not last_net:
        _record_security_event(
            action="SECURITY_ADMIN_LOGIN",
            target=user.username,
            details=f"Erster erfasster Admin-Login aus Netz {cur_net} (IP {ip})",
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
    """Ultra-lightweight brute-force gate (429 on locked login POSTs) & 403/404 burst detector.

    Normal GET/200/302 traffic performs zero DB queries and negligible CPU (<0.01ms).
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        ensure_csp_nonce(request)
        sec_txt = maybe_serve_security_txt(request)
        if sec_txt is not None:
            return apply_security_headers(request, sec_txt)

        # Active brute-force lockout ONLY on login POSTs
        if getattr(request, "method", "") == "POST":
            path_l = (getattr(request, "path", "") or "").lower()
            if path_l in LOGIN_PATHS or path_l.endswith("/login/"):
                ip = get_client_ip(request)
                if ip and cache.get(f"ops_sec:lock:{ip}"):
                    resp = HttpResponse(
                        "Zu viele fehlgeschlagene Anmeldeversuche. Bitte in 15 Minuten erneut versuchen.",
                        status=429,
                        content_type="text/plain; charset=utf-8",
                    )
                    resp["Retry-After"] = str(LOGIN_LOCK_SECONDS)
                    return apply_security_headers(request, resp)

        response = self.get_response(request)
        status = getattr(response, "status_code", 200)
        if status not in (403, 404):
            return apply_security_headers(request, response)

        ip = get_client_ip(request)
        if not ip:
            return apply_security_headers(request, response)

        if status == 404:
            path_l = (getattr(request, "path", "") or "").lower()
            if any(h in path_l for h in SCANNER_PATH_HINTS):
                cnt = _cache_incr_window(f"ops_sec:scan:{ip}", SCANNER_WINDOW)
                if cnt >= SCANNER_THRESHOLD and not _cooldown_active("scanner", ip):
                    # AuditLog only (no alert fatigue from internet background scanners)
                    details = f"Bot-/Exploit-Scanner von IP {ip}: {cnt} verdächtige 404-Anfragen in 10 Min. (zuletzt {request.path[:120]})"
                    _record_security_event(
                        action="SECURITY_SCANNER_PROBE",
                        target=request.path[:160],
                        details=details,
                        ip=ip,
                        request=request,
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
        return apply_security_headers(request, response)
