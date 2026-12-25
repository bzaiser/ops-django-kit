from pathlib import Path
import subprocess
import sys

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from ops_kit.models import UpdateSettings
from ops_kit.runtime import get_kit_target_status, read_kit_commits, write_kit_commits
from ops_kit.updater import _fetch_remote_head_sha, active_kit_repos


class Command(BaseCommand):
    help = "Synchronisiert alle aktiven Baukasten-Kits persistent nach /opt/ds-pkg (nur geänderte Commits)."
    requires_system_checks = []

    def add_arguments(self, parser):
        parser.add_argument(
            "--force",
            action="store_true",
            help="Installiert alle aktiven Kits unabhängig vom gespeicherten Commit neu.",
        )
        parser.add_argument(
            "--target",
            default="",
            help="Optionales Zielverzeichnis (Standard: DESIGN_STUDIO_TARGET / PYTHONPATH / /opt/ds-pkg).",
        )

    def handle(self, *args, **options):
        force = bool(options.get("force"))
        explicit_target = (options.get("target") or "").strip()
        if explicit_target:
            target = explicit_target
        else:
            target, target_err = get_kit_target_status()
            if target_err:
                raise CommandError(f"Kit-Sync abgebrochen: {target_err} (Bitte chown/chmod für /opt/ds-pkg prüfen).")
        base_dir = Path(getattr(settings, "BASE_DIR", "."))
        active = active_kit_repos()
        if not active:
            self.stdout.write("Keine aktiven Baukasten-Kits gefunden.")
            return

        stored = read_kit_commits(base_dir)
        updated_commits: dict[str, str] = {}
        updated_keys: list[str] = []
        unresolved_keys: list[str] = []

        for key, repo in active:
            remote_sha = _fetch_remote_head_sha(repo)
            local_sha = stored.get(key, "")
            pkg_missing_in_target = bool(target) and not (Path(target) / key).is_dir()

            if not remote_sha and not force and not pkg_missing_in_target and local_sha:
                unresolved_keys.append(key)
                self.stdout.write(self.style.WARNING(f"  ⚠ {key}: Remote-Commit nicht ermittelbar (GitHub/Netzwerk) — Stand lokal: {local_sha}"))
                self.stdout.flush()
                continue

            needs_install = force or pkg_missing_in_target or (not local_sha) or (bool(remote_sha) and remote_sha != local_sha)
            if not needs_install:
                self.stdout.write(f"  ✓ {key}: aktuell ({local_sha})")
                self.stdout.flush()
                continue

            reason = (
                "erzwungen"
                if force
                else (
                    "fehlt in Zielverzeichnis"
                    if pkg_missing_in_target
                    else (f"unbekannt -> {remote_sha or 'main'}" if not local_sha else f"{local_sha} -> {remote_sha}")
                )
            )
            self.stdout.write(f"  ↓ {key} ({reason})...")
            self.stdout.flush()
            zip_url = f"https://github.com/{repo}/archive/refs/heads/main.zip"
            cmd = [
                sys.executable,
                "-m",
                "pip",
                "install",
                "--upgrade",
                "--force-reinstall",
                "--no-deps",
                "--no-cache-dir",
            ]
            if target:
                cmd.extend(["--target", target])
            cmd.append(zip_url)

            try:
                subprocess.run(cmd, check=True, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=180)
            except subprocess.CalledProcessError as exc:
                err = (exc.stderr or exc.stdout or "").strip()[:400]
                raise CommandError(f"Sync für {key} fehlgeschlagen: {err}") from exc

            if remote_sha:
                updated_commits[key] = remote_sha
                if not write_kit_commits({key: remote_sha}, base_dir):
                    self.stdout.write(self.style.WARNING(f"  ⚠ {key}: Commit-Datei konnte nicht gespeichert werden."))
            updated_keys.append(key)

        all_commits = {**stored, **updated_commits}
        if all_commits:
            try:
                cfg = UpdateSettings.get_solo()
                known = dict(cfg.installed_commits_json or {})
                known.update(all_commits)
                cfg.installed_commits_json = known
                # Keep cached UI result in sync so /ops/updates/ immediately shows "Aktuell"
                if isinstance(cfg.last_result_json, dict):
                    items = list(cfg.last_result_json.get("items") or [])
                    for item in items:
                        k = item.get("key")
                        if k in all_commits:
                            item["local"] = all_commits[k]
                            if not item.get("remote") or item.get("remote") == all_commits[k]:
                                item["remote"] = all_commits[k]
                                item["update_available"] = False
                    has_more = any(i.get("update_available") for i in items)
                    cfg.last_result_json["items"] = items
                    cfg.last_result_json["has_updates"] = has_more
                    if not has_more:
                        cfg.last_status = "ok"
                cfg.save(update_fields=["installed_commits_json", "last_result_json", "last_status"])
            except Exception:
                pass

        from ops_kit.updater import ensure_kit_external_dependencies
        ext_deps = ensure_kit_external_dependencies(target_dir=target)
        if ext_deps:
            self.stdout.write(f"Externe Kit-Abhängigkeiten installiert: {', '.join(ext_deps)}")

        if updated_keys:
            dest_label = target or "site-packages"
            self.stdout.write(self.style.SUCCESS(f"Kits synchronisiert ({dest_label}): {', '.join(updated_keys)}"))
        elif unresolved_keys:
            self.stdout.write(self.style.WARNING(f"Kein Sync für {', '.join(unresolved_keys)} (Remote-Commit nicht erreichbar)."))
        else:
            self.stdout.write(self.style.SUCCESS("Alle aktiven Baukasten-Kits sind aktuell."))
