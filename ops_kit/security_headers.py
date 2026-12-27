"""Central HTTP security headers and RFC-9116 security.txt support for Baukasten apps.

Applied automatically via ``ops_kit.security_monitor.SecurityMonitorMiddleware`` so
every Baukasten app gets consistent production hardening without per-app boilerplate.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from email.utils import parseaddr
import os
import secrets

from django.conf import settings
from django.http import HttpResponse

DEFAULT_PERMISSIONS_POLICY = (
    "accelerometer=(), camera=(), geolocation=(), gyroscope=(), "
    "magnetometer=(), microphone=(), payment=(), usb=()"
)

DEFAULT_HSTS_SECONDS = 31536000  # 1 year


def _get_setting(name: str, default=None):
    val = getattr(settings, name, None)
    if val is not None:
        return val
    env_val = os.environ.get(name)
    if env_val is not None:
        return env_val
    return default


def _get_bool(name: str, default: bool = True) -> bool:
    val = _get_setting(name, None)
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    s = str(val).strip().lower()
    if s in ("1", "true", "yes", "on"):
        return True
    if s in ("0", "false", "no", "off", ""):
        return False
    return default


def _get_int(name: str, default: int) -> int:
    val = _get_setting(name, None)
    if val is None or val == "":
        return default
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def _is_https_request(request) -> bool:
    if request is None:
        return False
    try:
        if request.is_secure():
            return True
    except Exception:
        pass
    meta = getattr(request, "META", None) or {}
    proto = (meta.get("HTTP_X_FORWARDED_PROTO") or "").split(",")[0].strip().lower()
    return proto == "https"


def _merge_directive(base: str, extra_setting: str) -> str:
    extra = str(_get_setting(extra_setting, "") or "").strip()
    if not extra:
        return base
    return f"{base} {extra}"


def ensure_csp_nonce(request) -> str:
    """Attach and return a per-request CSP nonce string."""
    if request is None:
        return ""
    nonce = getattr(request, "csp_nonce", "")
    if not nonce:
        nonce = secrets.token_urlsafe(16)
        try:
            request.csp_nonce = nonce
        except Exception:
            return ""
    return nonce


def build_csp_header(request=None, strict_script: bool = False) -> str:
    """Build a Baukasten-compatible Content-Security-Policy header value.

    When ``strict_script`` is True (or ``request._ops_strict_csp`` is set by a
    public frontend view), ``script-src`` drops ``'unsafe-inline'`` and uses a
    per-request ``'nonce-...'`` instead.
    """
    override = _get_setting("OPS_SECURITY_CSP", None)
    if override is not None:
        val = str(override).strip()
        if val.lower() in ("", "off", "none", "disabled"):
            return ""
        return val

    use_strict = bool(strict_script or (request is not None and getattr(request, "_ops_strict_csp", False)))
    if use_strict:
        nonce = ensure_csp_nonce(request)
        script_base = f"script-src 'self' 'nonce-{nonce}'" if nonce else "script-src 'self'"
    else:
        script_base = "script-src 'self' 'unsafe-inline'"

    directives = [
        "default-src 'self'",
        _merge_directive(script_base, "OPS_SECURITY_CSP_EXTRA_SCRIPT"),
        _merge_directive("style-src 'self' 'unsafe-inline'", "OPS_SECURITY_CSP_EXTRA_STYLE"),
        _merge_directive("img-src 'self' data: blob: https:", "OPS_SECURITY_CSP_EXTRA_IMG"),
        _merge_directive("font-src 'self' data:", "OPS_SECURITY_CSP_EXTRA_FONT"),
        _merge_directive("connect-src 'self'", "OPS_SECURITY_CSP_EXTRA_CONNECT"),
        _merge_directive("frame-src 'self'", "OPS_SECURITY_CSP_EXTRA_FRAME"),
        "frame-ancestors 'self'",
        "object-src 'none'",
        "base-uri 'self'",
        "form-action 'self'",
    ]
    if not getattr(settings, "DEBUG", False) and _is_https_request(request):
        directives.append("upgrade-insecure-requests")
    return "; ".join(directives)


def apply_security_headers(request, response):
    """Apply default HTTP security headers without overwriting view-specific headers."""
    if response is None or not _get_bool("OPS_SECURITY_HEADERS_ENABLED", True):
        return response

    response.setdefault("X-Content-Type-Options", "nosniff")

    if not getattr(response, "xframe_options_exempt", False):
        xfo = (getattr(settings, "X_FRAME_OPTIONS", None) or "SAMEORIGIN").strip()
        if xfo:
            response.setdefault("X-Frame-Options", xfo)

    referrer = (getattr(settings, "SECURE_REFERRER_POLICY", None) or "strict-origin-when-cross-origin").strip()
    if referrer:
        response.setdefault("Referrer-Policy", referrer)

    perm_policy = str(_get_setting("OPS_SECURITY_PERMISSIONS_POLICY", DEFAULT_PERMISSIONS_POLICY) or "").strip()
    if perm_policy and perm_policy.lower() not in ("off", "disabled"):
        response.setdefault("Permissions-Policy", perm_policy)

    coop = (getattr(settings, "SECURE_CROSS_ORIGIN_OPENER_POLICY", None) or "same-origin").strip()
    if coop:
        response.setdefault("Cross-Origin-Opener-Policy", coop)

    if "Content-Security-Policy" not in response and "Content-Security-Policy-Report-Only" not in response:
        strict_flag = bool(
            (request is not None and getattr(request, "_ops_strict_csp", False))
            or getattr(response, "_ops_strict_csp", False)
        )
        csp = build_csp_header(request, strict_script=strict_flag)
        if csp:
            header_name = (
                "Content-Security-Policy-Report-Only"
                if _get_bool("OPS_SECURITY_CSP_REPORT_ONLY", False)
                else "Content-Security-Policy"
            )
            response[header_name] = csp

    if (
        not getattr(settings, "DEBUG", False)
        and _is_https_request(request)
        and "Strict-Transport-Security" not in response
    ):
        hsts_seconds = max(0, _get_int("OPS_SECURITY_HSTS_SECONDS", DEFAULT_HSTS_SECONDS))
        if hsts_seconds > 0:
            parts = [f"max-age={hsts_seconds}"]
            if _get_bool("OPS_SECURITY_HSTS_INCLUDE_SUBDOMAINS", True):
                parts.append("includeSubDomains")
            if _get_bool("OPS_SECURITY_HSTS_PRELOAD", False):
                parts.append("preload")
            response["Strict-Transport-Security"] = "; ".join(parts)

    if "X-Powered-By" in response:
        del response["X-Powered-By"]

    return response


def _clean_host(request) -> str:
    try:
        host = (request.get_host() or "").strip()
    except Exception:
        host = ((getattr(request, "META", None) or {}).get("HTTP_HOST") or "").strip()
    if ":" in host and not host.startswith("["):
        host = host.split(":", 1)[0]
    return host.lower()


def _resolve_security_contact(host: str) -> str:
    explicit = str(_get_setting("OPS_SECURITY_CONTACT", "") or "").strip()
    if explicit:
        if "://" in explicit or explicit.lower().startswith("mailto:"):
            return explicit
        if "@" in explicit:
            return f"mailto:{explicit}"
        return explicit

    default_from = str(getattr(settings, "DEFAULT_FROM_EMAIL", "") or "").strip()
    _name, addr = parseaddr(default_from)
    if addr and "@" in addr:
        domain = addr.rsplit("@", 1)[1].lower()
        if domain not in ("localhost", "example.com") and not domain.endswith((".local", ".internal")):
            return f"mailto:{addr}"

    if host and host not in ("localhost", "127.0.0.1", "testserver"):
        return f"mailto:security@{host}"
    return "mailto:security@localhost"


def maybe_serve_security_txt(request):
    """Serve RFC-9116 /.well-known/security.txt directly unless disabled."""
    if request is None:
        return None
    if getattr(request, "path", "") != "/.well-known/security.txt":
        return None
    if getattr(request, "method", "") not in ("GET", "HEAD"):
        return None
    if not _get_bool("OPS_SECURITY_TXT_ENABLED", True):
        return None

    host = _clean_host(request)
    contact = _resolve_security_contact(host)
    expires = (datetime.now(timezone.utc) + timedelta(days=180)).strftime("%Y-%m-%dT%H:%M:%SZ")

    lines = [
        f"Contact: {contact}",
        f"Expires: {expires}",
        "Preferred-Languages: de, en",
    ]
    if host and host not in ("localhost", "127.0.0.1", "testserver"):
        lines.append(f"Canonical: https://{host}/.well-known/security.txt")

    body = "\n".join(lines) + "\n"
    resp = HttpResponse(body, status=200, content_type="text/plain; charset=utf-8")
    resp["Cache-Control"] = "public, max-age=86400"
    return resp
