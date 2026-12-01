"""DSGVO retention & hygiene cleanup command (dry-run by default).

- Cleans expired Django sessions (clearsessions).
- Optionally purges completed/cancelled public form inbox entries older than --inbox-days (default 180).
- Never touches finance_kit / accounting records (10-year AO/HGB retention).
"""
from __future__ import annotations

from datetime import timedelta

from django.apps import apps
from django.core.management import call_command
from django.core.management.base import BaseCommand
from django.utils import timezone


class Command(BaseCommand):
    help = "DSGVO-Aufbewahrungs- & Session-Bereinigung (--dry-run Standard, --apply zum Ausführen)."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="Änderungen wirklich durchführen (sonst Dry-Run).")
        parser.add_argument("--inbox-days", type=int, default=180, help="Aufbewahrung abgeschlossener Formular-Einträge in Tagen (Standard: 180).")

    def handle(self, *args, **options):
        apply = bool(options.get("apply"))
        inbox_days = max(30, int(options.get("inbox_days") or 180))
        cutoff = timezone.now() - timedelta(days=inbox_days)

        # 1. Expired sessions
        expired_sessions = 0
        if apps.is_installed("django.contrib.sessions"):
            from django.contrib.sessions.models import Session
            expired_sessions = Session.objects.filter(expire_date__lt=timezone.now()).count()

        # 2. Old closed form_inbox entries (never finance_kit!)
        old_inbox_qs = None
        old_inbox_count = 0
        if apps.is_installed("list_kit"):
            try:
                from list_kit.models import Entry
                old_inbox_qs = Entry.objects.filter(
                    collection__template__content_type="form_inbox",
                    is_completed=True,
                    updated_at__lt=cutoff,
                )
                old_inbox_count = old_inbox_qs.count()
            except Exception:
                old_inbox_qs = None

        self.stdout.write(
            f"DSGVO-Prüfung: {expired_sessions} abgelaufene Session(s), "
            f"{old_inbox_count} abgeschlossene Formular-Einträge (> {inbox_days} Tage). "
            f"(Buchhaltungsdaten in finance_kit bleiben geschützt.)"
        )

        if not apply:
            self.stdout.write("Dry-Run: Keine Daten gelöscht. Mit --apply ausführen.")
            return

        if expired_sessions:
            call_command("clearsessions")
        if old_inbox_qs is not None and old_inbox_count:
            old_inbox_qs.delete()
        self.stdout.write(self.style.SUCCESS("DSGVO-Bereinigung abgeschlossen."))
