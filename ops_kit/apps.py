import logging
import threading

from django.apps import AppConfig

_log_local = threading.local()


class _AuditLogHandler(logging.Handler):
    """Capture Python WARNING/ERROR/CRITICAL records into existing AuditLog."""

    def emit(self, record):
        if getattr(_log_local, "in_emit", False) or record.levelno < logging.WARNING:
            return
        if (record.name or "").startswith(("django.db", "ops_kit.apps")):
            return
        _log_local.in_emit = True
        try:
            from django.db import connection
            if not connection.usable_connection():
                return
            from .models import AuditLog

            lvl = "CRITICAL" if record.levelno >= logging.CRITICAL else ("ERROR" if record.levelno >= logging.ERROR else "WARNING")
            msg = self.format(record) if self.formatter else record.getMessage()
            if record.exc_info:
                import traceback
                tb = "".join(traceback.format_exception(*record.exc_info))[-1500:]
                msg = f"{msg}\n{tb}".strip()
            AuditLog.objects.create(
                action=f"LOG_{lvl}",
                target=(record.name or "app")[:160],
                details=msg[:3000],
            )
            # Keep LOG_* rows bounded (max 300)
            old_ids = list(
                AuditLog.objects.filter(action__startswith="LOG_")
                .order_by("-id")
                .values_list("id", flat=True)[300:350]
            )
            if old_ids:
                AuditLog.objects.filter(id__in=old_ids).delete()
        except Exception:
            pass
        finally:
            _log_local.in_emit = False


class OpsKitConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "ops_kit"
    verbose_name = "Ops, Health & Audit Kit"

    def ready(self):
        root_logger = logging.getLogger()
        if not any(isinstance(h, _AuditLogHandler) for h in root_logger.handlers):
            h = _AuditLogHandler(level=logging.WARNING)
            root_logger.addHandler(h)
        try:
            from .security_monitor import connect_security_signals
            connect_security_signals()
        except Exception:
            pass
        try:
            from notify_kit.registry import register_notification_topic
        except Exception:
            return
        register_notification_topic(
            key="ops.update_available",
            label="GitHub-Updates verfügbar",
            description="Informiert Administratoren, sobald neue Updates auf GitHub gefunden wurden.",
            icon="bi-cloud-arrow-down",
            default_enabled=True,
            staff_only=True,
        )
        register_notification_topic(
            key="ops.update_error",
            label="Update fehlgeschlagen",
            description="Informiert Administratoren über Fehler bei der Update-Prüfung oder Installation.",
            icon="bi-exclamation-triangle",
            default_enabled=True,
            staff_only=True,
        )
        register_notification_topic(
            key="ops.security_alert",
            label="Sicherheits- & Aktivitätswarnungen",
            description="Informiert Administratoren über Brute-Force-Logins, neue Admin-IPs, Rechte-Änderungen oder Scanner-Spikes.",
            icon="bi-shield-exclamation",
            default_enabled=True,
            staff_only=True,
        )
