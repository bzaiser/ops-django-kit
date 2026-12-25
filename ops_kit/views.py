import os
import shutil
import threading
import uuid
from pathlib import Path

from django.conf import settings
from django.contrib import messages
from django.contrib.admin.views.decorators import staff_member_required
from django.db import connection, connections
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from .models import AuditLog, UpdateSettings, log_audit
from .updater import (
    KIT_METADATA,
    active_kit_repos,
    apply_nas_updates,
    check_github_updates,
    get_optional_kits_catalog,
    get_protected_kits,
    install_kit_package,
    is_desktop_frozen,
    remove_kit_package,
)


_BOOT_ID = uuid.uuid4().hex[:12]


def healthz_view(request):
    db_ok = True
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
            cursor.fetchone()
    except Exception:
        db_ok = False

    base_dir = str(getattr(settings, "BASE_DIR", "."))
    disk_free_mb = round(shutil.disk_usage(base_dir).free / (1024 * 1024), 1)
    status_code = 200 if db_ok else 503
    return JsonResponse(
        {
            "status": "ok" if db_ok else "error",
            "db": db_ok,
            "disk_free_mb": disk_free_mb,
            "app": getattr(settings, "DESIGN_STUDIO_APP_NAME", "App"),
            "boot_id": _BOOT_ID,
        },
        status=status_code,
    )


@staff_member_required
def audit_log_view(request):
    flt = (request.GET.get("filter") or "").strip().lower()
    qs = AuditLog.objects.select_related("user")
    if flt == "security":
        qs = qs.filter(action__startswith="SECURITY_")
    elif flt == "ops":
        qs = qs.exclude(action__startswith="SECURITY_")
    else:
        flt = ""
    logs = qs[:200]
    sec_count = AuditLog.objects.filter(action__startswith="SECURITY_").count()
    return render(request, "ops_kit/audit_log.html", {
        "logs": logs,
        "active_filter": flt,
        "sec_count": sec_count,
    })


_UPDATE_THREAD = None


def _is_update_thread_alive() -> bool:
    return bool(_UPDATE_THREAD is not None and _UPDATE_THREAD.is_alive())


def _is_single_process_server() -> bool:
    if Path("/.dockerenv").exists() or os.environ.get("RUNNING_IN_DOCKER"):
        return False
    if "gunicorn" in os.environ.get("SERVER_SOFTWARE", "").lower():
        return False
    return True


def _recover_stale_running_status(cfg: UpdateSettings) -> UpdateSettings:
    """Recover from stuck 'running' state when dev runserver reloads mid-update."""
    if cfg.last_status == "running" and not _is_update_thread_alive() and _is_single_process_server():
        cfg.last_status = "error"
        note = "Update-Prozess wurde durch Server-Neustart unterbrochen."
        if note not in (cfg.last_log or ""):
            cfg.last_log = f"{cfg.last_log}\n{note}".strip()
        cfg.save(update_fields=["last_status", "last_log"])
    return cfg


@staff_member_required
def updates_view(request):
    global _UPDATE_THREAD
    cfg = UpdateSettings.get_solo()
    if request.method == "POST":
        action = request.POST.get("action", "save_config")
        if action == "save_config":
            cfg.enabled = bool(request.POST.get("enabled"))
            cfg.check_on_startup = bool(request.POST.get("check_on_startup"))
            cfg.auto_apply_kits = bool(request.POST.get("auto_apply_kits"))
            try:
                cfg.check_interval_hours = max(1, min(168, int(request.POST.get("check_interval_hours") or 24)))
            except (TypeError, ValueError):
                cfg.check_interval_hours = 24
            raw_repo = (request.POST.get("github_repo") or "").strip()[:160]
            if raw_repo:
                import re
                if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", raw_repo):
                    messages.error(request, "Ungültiges GitHub-Repository-Format (erwartet: owner/repo).")
                    return redirect("ops_kit:updates")
            cfg.github_repo = raw_repo
            cfg.save()
            messages.success(request, "Update-Einstellungen gespeichert.")
        elif action == "check_now":
            res = check_github_updates(cfg, force=True)
            if res.get("has_updates"):
                messages.warning(request, "Neue Updates auf GitHub verfügbar.")
            else:
                messages.success(request, "Alles aktuell.")
        elif action == "apply_now":
            if is_desktop_frozen():
                messages.info(request, "Im Desktop-Modus (.exe) bitte das Release über den Download-Link installieren.")
            elif cfg.last_status == "running" and _is_update_thread_alive():
                messages.info(request, "Update läuft bereits im Hintergrund.")
            else:
                cfg.last_status = "running"
                items = (cfg.last_result_json or {}).get("items") or []
                upd_targets = [i.get("repo", i.get("key")) for i in items if i.get("update_available")]
                target_str = ", ".join(upd_targets) if upd_targets else "App & Pakete"
                cfg.last_log = f"Update gestartet ({target_str}) — bitte warten..."
                cfg.save(update_fields=["last_status", "last_log"])
                user_id = getattr(request.user, "pk", None)

                def _bg_apply():
                    try:
                        from django.contrib.auth import get_user_model
                        u = get_user_model().objects.filter(pk=user_id).first() if user_id else None
                        apply_nas_updates(UpdateSettings.get_solo(), reload_gunicorn=True, user=u)
                    except Exception as exc:
                        try:
                            c = UpdateSettings.get_solo()
                            c.last_status = "error"
                            c.last_log = f"Update fehlgeschlagen: {exc}"
                            c.save(update_fields=["last_status", "last_log"])
                        except Exception:
                            pass
                    finally:
                        connections.close_all()

                _UPDATE_THREAD = threading.Thread(target=_bg_apply, daemon=True)
                _UPDATE_THREAD.start()
                messages.info(request, "Update läuft im Hintergrund — Seite aktualisiert sich automatisch.")
        elif action == "install_kit":
            kit_key = (request.POST.get("kit_key") or "").strip()
            mods = request.POST.getlist("domain_modules")
            if kit_key == "domain_kit" and mods:
                profile = ",".join(mods)
            else:
                profile = (request.POST.get("profile") or "all").strip()
            if is_desktop_frozen():
                messages.info(request, "Nachinstallation im Desktop-Modus (.exe) nicht verfügbar.")
            elif cfg.last_status == "running" and _is_update_thread_alive():
                messages.info(request, "Ein Installationsvorgang läuft bereits im Hintergrund.")
            else:
                cfg.last_status = "running"
                cfg.last_log = f"Installiere {kit_key} (Profil: {profile}) von GitHub..."
                cfg.save(update_fields=["last_status", "last_log"])
                user_id = getattr(request.user, "pk", None)

                def _bg_install():
                    try:
                        from django.contrib.auth import get_user_model
                        u = get_user_model().objects.filter(pk=user_id).first() if user_id else None
                        install_kit_package(kit_key, user=u, profile=profile)
                    except Exception as exc:
                        try:
                            c = UpdateSettings.get_solo()
                            c.last_status = "error"
                            c.last_log = f"Installation von {kit_key} fehlgeschlagen: {exc}"
                            c.save(update_fields=["last_status", "last_log"])
                        except Exception:
                            pass
                    finally:
                        connections.close_all()

                _UPDATE_THREAD = threading.Thread(target=_bg_install, daemon=True)
                _UPDATE_THREAD.start()
                messages.info(request, f"Installiere {kit_key} im Hintergrund — Seite aktualisiert sich automatisch.")
        elif action == "remove_kit":
            kit_key = (request.POST.get("kit_key") or "").strip()
            purge_db = bool(request.POST.get("purge_db"))
            if is_desktop_frozen():
                messages.info(request, "Entfernen im Desktop-Modus (.exe) nicht verfügbar.")
            elif kit_key in get_protected_kits():
                messages.warning(request, f"Basis-Kit '{kit_key}' kann nicht entfernt werden.")
            elif cfg.last_status == "running" and _is_update_thread_alive():
                messages.info(request, "Ein Vorgang läuft bereits im Hintergrund.")
            else:
                cfg.last_status = "running"
                cfg.last_log = f"Entferne {kit_key}..."
                cfg.save(update_fields=["last_status", "last_log"])
                user_id = getattr(request.user, "pk", None)

                def _bg_remove():
                    try:
                        from django.contrib.auth import get_user_model
                        u = get_user_model().objects.filter(pk=user_id).first() if user_id else None
                        remove_kit_package(kit_key, purge_db=purge_db, user=u)
                    except Exception as exc:
                        try:
                            c = UpdateSettings.get_solo()
                            c.last_status = "error"
                            c.last_log = f"Entfernen von {kit_key} fehlgeschlagen: {exc}"
                            c.save(update_fields=["last_status", "last_log"])
                        except Exception:
                            pass
                    finally:
                        connections.close_all()

                _UPDATE_THREAD = threading.Thread(target=_bg_remove, daemon=True)
                _UPDATE_THREAD.start()
                messages.info(request, f"Entferne {kit_key} im Hintergrund — Server startet neu...")
        elif action == "save_domain_modules":
            try:
                from django.apps import apps
                if apps.is_installed("domain_kit"):
                    DMS = apps.get_model("domain_kit", "DomainModuleSettings")
                    solo = DMS.get_solo()
                    mods = request.POST.getlist("domain_modules")
                    solo.enable_master_data = "master_data" in mods
                    solo.enable_persons = "persons" in mods
                    solo.enable_addresses = "persons" in mods
                    solo.enable_documents = "documents" in mods
                    solo.enable_assets = "assets" in mods
                    solo.enable_inventory = "assets" in mods
                    solo.enable_contracts = "assets" in mods
                    solo.enable_accounts = "assets" in mods
                    solo.enable_global_search = "global_search" in mods
                    solo.save()
                    messages.success(request, "Stammdaten-Teilbereiche erfolgreich gespeichert.")
                else:
                    messages.warning(request, "Domain-Kit ist nicht installiert.")
            except Exception as exc:
                messages.error(request, f"Fehler beim Speichern der Teilbereiche: {exc}")
        next_url = (request.POST.get("next") or "").strip()
        if next_url and url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}):
            return redirect(next_url)
        return redirect("ops_kit:updates")

    return render(request, "ops_kit/updates.html", get_updates_context())


def get_updates_context():
    cfg = _recover_stale_running_status(UpdateSettings.get_solo())
    result = cfg.last_result_json or {}
    domain_installed = "domain_kit" in set(getattr(settings, "INSTALLED_APPS", []))
    domain_modules = None
    if domain_installed:
        try:
            from django.apps import apps
            if apps.is_installed("domain_kit"):
                DMS = apps.get_model("domain_kit", "DomainModuleSettings")
                if DMS and hasattr(DMS, "get_solo"):
                    solo = DMS.get_solo()
                    domain_modules = {
                        "master_data": bool(solo.enable_master_data),
                        "persons": bool(solo.enable_persons),
                        "documents": bool(solo.enable_documents),
                        "assets": bool(solo.enable_assets),
                        "global_search": bool(solo.enable_global_search),
                    }
        except Exception:
            domain_modules = None

    protected = get_protected_kits()
    installed_kits = []
    for key, repo in active_kit_repos():
        label, _ = KIT_METADATA.get(key, (key, ""))
        installed_kits.append({
            "key": key,
            "label": label,
            "repo": repo,
            "removable": key not in protected,
        })

    features_ctx = {}
    try:
        from design_studio.features import get_features_editor_context
        features_ctx = get_features_editor_context()
    except Exception:
        features_ctx = {}

    return {
        "cfg": cfg,
        "has_github_token": bool((os.environ.get("OPS_GITHUB_TOKEN") or os.environ.get("GITHUB_TOKEN") or "").strip()),
        "items": result.get("items") or [],
        "has_updates": bool(result.get("has_updates")),
        "is_desktop": is_desktop_frozen(),
        "optional_kits": get_optional_kits_catalog(),
        "installed_kits": installed_kits,
        "protected_kits": protected,
        "domain_installed": domain_installed,
        "domain_removable": "domain_kit" not in protected,
        "domain_modules": domain_modules,
        **features_ctx,
    }


@staff_member_required
def status_json_view(request):
    cfg = _recover_stale_running_status(UpdateSettings.get_solo())
    return JsonResponse({
        "status": cfg.last_status,
        "log": cfg.last_log or "",
        "last_checked_at": cfg.last_checked_at.isoformat() if cfg.last_checked_at else None,
        "boot_id": _BOOT_ID,
    })


def get_backups_context() -> dict:
    from .backup_service import (
        get_default_backup_dir,
        get_real_accessible_shares,
        is_running_in_docker,
        is_same_volume_as_app,
        list_backups,
        resolve_backup_dir,
    )

    cfg = UpdateSettings.get_solo()
    shares = get_real_accessible_shares()
    has_external_mount = any(s.get("is_other_volume") for s in shares)
    resolved_dir = resolve_backup_dir(cfg.backup_path)
    return {
        "cfg": cfg,
        "default_backup_dir": get_default_backup_dir(),
        "resolved_backup_dir": resolved_dir,
        "available_shares": shares,
        "is_in_docker": is_running_in_docker(),
        "has_external_mount": has_external_mount,
        "is_same_volume": is_same_volume_as_app(resolved_dir),
        "backups": list_backups(cfg.backup_path),
        "ops_unread_log_errors": _get_unread_log_errors(cfg),
    }


@staff_member_required
def backups_view(request):
    import os
    from django.utils.http import url_has_allowed_host_and_scheme
    from .backup_service import (
        get_default_backup_dir,
        resolve_backup_dir,
        test_directory_writable,
    )

    cfg = UpdateSettings.get_solo()
    next_url = (request.POST.get("next") or "").strip()
    if next_url and not url_has_allowed_host_and_scheme(
        next_url, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        next_url = ""
    redirect_target = next_url or "ops_kit:backups"

    if request.method == "POST":
        action = request.POST.get("action") or "save_backup_config"
        if action == "save_backup_config":
            freq = (request.POST.get("backup_frequency") or "weekly").strip()
            cfg.backup_frequency = freq if freq in ("never", "daily", "weekly", "monthly") else "weekly"
            raw_path = (request.POST.get("backup_path") or "").strip()[:500]
            if raw_path:
                from pathlib import Path
                from django.conf import settings as dj_settings
                try:
                    resolved = Path(raw_path).resolve()
                except Exception:
                    messages.error(request, "Ungültiger Sicherungspfad.")
                    return redirect(redirect_target)
                forbidden_roots = [
                    getattr(dj_settings, "STATIC_ROOT", None),
                    getattr(dj_settings, "MEDIA_ROOT", None),
                ]
                for fr in forbidden_roots:
                    if fr:
                        fr_res = Path(fr).resolve()
                        if resolved == fr_res or fr_res in resolved.parents:
                            messages.error(request, "Sicherungspfad darf nicht im öffentlichen Static- oder Media-Verzeichnis liegen.")
                            return redirect(redirect_target)
                allowed_roots = [Path(get_default_backup_dir()).resolve(), Path("/backups").resolve()]
                import sys, tempfile
                if getattr(dj_settings, "DEBUG", False) or "test" in " ".join(sys.argv).lower():
                    allowed_roots.append(Path(tempfile.gettempdir()).resolve())
                for ar in getattr(dj_settings, "OPS_ALLOWED_BACKUP_DIRS", ()):
                    if ar:
                        allowed_roots.append(Path(ar).resolve())
                if not any(resolved == ar or ar in resolved.parents for ar in allowed_roots):
                    messages.error(request, "Sicherungspfad liegt außerhalb der erlaubten Backup-Verzeichnisse.")
                    return redirect(redirect_target)
                ok, err = test_directory_writable(raw_path)
                if not ok:
                    messages.error(request, f"Sicherungspfad nicht beschreibbar: {err}")
                    return redirect(redirect_target)
            cfg.backup_path = raw_path
            try:
                cfg.backup_max_keep = max(1, min(100, int(request.POST.get("backup_max_keep") or 10)))
            except (TypeError, ValueError):
                cfg.backup_max_keep = 10
            cfg.backup_before_update = bool(request.POST.get("backup_before_update"))
            cfg.save(update_fields=["backup_frequency", "backup_path", "backup_max_keep", "backup_before_update"])
            log_audit(request.user, "backup_config_saved", "UpdateSettings", f"freq={cfg.backup_frequency}, keep={cfg.backup_max_keep}", request=request)
            messages.success(request, "Backup-Einstellungen gespeichert.")
        elif action == "delete_backup":
            fname = os.path.basename(request.POST.get("filename") or "")
            if fname.startswith(("app_backup_", "backup_")) and fname.endswith((".zip", ".json")):
                target_dir = resolve_backup_dir(cfg.backup_path)
                fp = os.path.join(target_dir, fname)
                if os.path.isfile(fp):
                    os.remove(fp)
                    messages.success(request, f"Sicherung „{fname}“ gelöscht.")
        return redirect(redirect_target)

    return render(request, "ops_kit/backups.html", get_backups_context())


@staff_member_required
@require_POST
def backup_start_view(request):
    from .backup_service import start_background_backup

    cfg = UpdateSettings.get_solo()
    try:
        job_id, target_dir = start_background_backup(cfg)
        log_audit(request.user, "backup_started", target_dir, f"job={job_id}", request=request)
        return JsonResponse({"ok": True, "job_id": job_id, "target_directory": target_dir})
    except Exception as exc:
        return JsonResponse({"ok": False, "error": str(exc)}, status=400)


@staff_member_required
def backup_status_view(request, job_id):
    from .backup_service import get_job_status

    job = get_job_status(job_id)
    if not job:
        return JsonResponse({"ok": False, "status": "not_found"}, status=404)
    return JsonResponse({
        "ok": True,
        "status": job.get("status"),
        "progress": job.get("progress", 0),
        "step_label": job.get("step_label", ""),
        "filename": job.get("filename", ""),
        "error": job.get("error"),
    })


@staff_member_required
def backup_download_view(request, filename):
    import os
    from django.http import FileResponse, Http404
    from .backup_service import resolve_backup_dir

    safe_name = os.path.basename(filename or "")
    if not safe_name.startswith(("app_backup_", "backup_")) or not safe_name.endswith((".zip", ".json")):
        raise Http404()
    cfg = UpdateSettings.get_solo()
    fp = os.path.join(resolve_backup_dir(cfg.backup_path), safe_name)
    if not os.path.isfile(fp):
        raise Http404()
    return FileResponse(open(fp, "rb"), as_attachment=True, filename=safe_name)


def cleanup_scan_view(request):
    if not request.user.is_authenticated or not request.user.is_staff:
        return JsonResponse({"ok": False, "error": "Nur für Administratoren."}, status=403)
    from .cleanup import scan_garbage

    return JsonResponse(scan_garbage())


@require_POST
def cleanup_run_view(request):
    if not request.user.is_authenticated or not request.user.is_staff:
        return JsonResponse({"ok": False, "error": "Nur für Administratoren."}, status=403)
    import json
    from .cleanup import run_cleanup

    try:
        payload = json.loads(request.body.decode("utf-8") or "{}") if request.content_type == "application/json" else {}
    except Exception:
        payload = {}

    confirm = str(payload.get("confirm") or request.POST.get("confirm") or "").strip()
    if confirm != "1":
        return JsonResponse(
            {"ok": False, "error": "Bitte bestätigen Sie die Bereinigung vor der Ausführung."},
            status=400,
        )

    categories = payload.get("categories") if isinstance(payload.get("categories"), list) else request.POST.getlist("categories")
    valid_cats = {"orphan_media", "expired_sessions", "old_read_notifications", "sqlite_vacuum"}
    chosen = [c for c in (categories or []) if c in valid_cats]
    if not chosen:
        return JsonResponse(
            {"ok": False, "error": "Bitte mindestens eine Kategorie zur Bereinigung auswählen."},
            status=400,
        )

    selected_files = payload.get("selected_files") if isinstance(payload.get("selected_files"), list) else None
    summary = run_cleanup(chosen, selected_files=selected_files)
    log_audit(
        request.user,
        "ops.cleanup",
        target=", ".join(chosen),
        details=summary,
        request=request,
    )
    return JsonResponse({"ok": True, "summary": summary})


def diagnostics_json_view(request):
    if not request.user.is_authenticated or not request.user.is_staff:
        return JsonResponse({"ok": False, "error": "Nur für Administratoren."}, status=403)
    from .diagnostics import get_system_health

    return JsonResponse(get_system_health())


@require_POST
def diagnostics_test_email_view(request):
    if not request.user.is_authenticated or not request.user.is_staff:
        return JsonResponse({"ok": False, "error": "Nur für Administratoren."}, status=403)
    import json
    from .diagnostics import send_diagnostic_test_email

    try:
        payload = json.loads(request.body.decode("utf-8") or "{}") if request.content_type == "application/json" else {}
    except Exception:
        payload = {}
    to_email = (payload.get("email") or request.POST.get("email") or request.user.email or "").strip()
    ok, msg = send_diagnostic_test_email(to_email)
    log_audit(
        request.user,
        "ops.test_email",
        target=to_email or "—",
        details={"ok": ok, "message": msg},
        request=request,
    )
    return JsonResponse({"ok": ok, "message": msg}, status=200 if ok else 400)


def _classify_log_level(action: str) -> str:
    act = (action or "").upper()
    if act in ("LOG_CRITICAL",) or "CRITICAL" in act:
        return "CRITICAL"
    if act in ("LOG_ERROR", "SECURITY_BRUTE_FORCE") or act.endswith("_ERROR") or act.endswith("_FAILED"):
        return "ERROR"
    if act == "LOG_WARNING" or act.startswith("SECURITY_"):
        return "WARNING"
    return "INFO"


def _get_logs_ts(cfg: UpdateSettings, key: str):
    from django.utils.dateparse import parse_datetime

    raw = (cfg.last_result_json or {}).get(key) if isinstance(cfg.last_result_json, dict) else None
    if not raw:
        return None
    dt = parse_datetime(str(raw))
    if dt and timezone.is_naive(dt):
        dt = timezone.make_aware(dt)
    return dt


def _get_logs_read_at(cfg: UpdateSettings):
    return _get_logs_ts(cfg, "logs_read_at")


def _get_logs_cleared_at(cfg: UpdateSettings):
    return _get_logs_ts(cfg, "logs_cleared_at")


def _get_unread_log_errors(cfg: UpdateSettings | None = None) -> int:
    try:
        cfg = cfg or UpdateSettings.get_solo()
        read_at = _get_logs_read_at(cfg)
        qs = AuditLog.objects.filter(
            action__in=("LOG_ERROR", "LOG_CRITICAL", "SECURITY_BRUTE_FORCE")
        )
        if read_at:
            qs = qs.filter(created_at__gt=read_at)
        return qs.count()
    except Exception:
        return 0


def logs_json_view(request):
    if not request.user.is_authenticated or not request.user.is_staff:
        return JsonResponse({"ok": False, "error": "Nur für Administratoren."}, status=403)
    level_flt = (request.GET.get("level") or "all").strip().lower()
    cfg = UpdateSettings.get_solo()
    read_at = _get_logs_read_at(cfg)
    cleared_at = _get_logs_cleared_at(cfg)
    entries = []
    counts = {"all": 0, "warning": 0, "error": 0}
    log_qs = AuditLog.objects.select_related("user")
    if cleared_at:
        log_qs = log_qs.filter(created_at__gt=cleared_at)
    for row in log_qs.order_by("-created_at")[:200]:
        lvl = _classify_log_level(row.action)
        counts["all"] += 1
        if lvl == "WARNING":
            counts["warning"] += 1
        elif lvl in ("ERROR", "CRITICAL"):
            counts["error"] += 1
        if level_flt == "warning" and lvl != "WARNING":
            continue
        if level_flt == "error" and lvl not in ("ERROR", "CRITICAL"):
            continue
        entries.append({
            "id": row.id,
            "level": lvl,
            "action": row.action,
            "target": row.target,
            "details": row.details,
            "user": row.user.username if row.user else "System",
            "created_at": timezone.localtime(row.created_at).strftime("%d.%m.%Y %H:%M:%S"),
            "is_unread": bool(lvl in ("ERROR", "CRITICAL") and (not read_at or row.created_at > read_at)),
        })
    return JsonResponse({
        "ok": True,
        "entries": entries[:150],
        "counts": counts,
        "unread_errors": _get_unread_log_errors(cfg),
    })


@require_POST
def logs_action_view(request):
    if not request.user.is_authenticated or not request.user.is_staff:
        return JsonResponse({"ok": False, "error": "Nur für Administratoren."}, status=403)
    import json

    try:
        payload = json.loads(request.body.decode("utf-8") or "{}") if request.content_type == "application/json" else {}
    except Exception:
        payload = {}
    act = (payload.get("action") or request.POST.get("action") or "").strip()
    cfg = UpdateSettings.get_solo()
    res_json = dict(cfg.last_result_json) if isinstance(cfg.last_result_json, dict) else {}
    if act == "clear":
        AuditLog.objects.filter(action__startswith="LOG_").delete()
        now_iso = timezone.now().isoformat()
        res_json["logs_cleared_at"] = now_iso
        res_json["logs_read_at"] = now_iso
        cfg.last_result_json = res_json
        cfg.save(update_fields=["last_result_json"])
    elif act == "mark_read":
        res_json["logs_read_at"] = timezone.now().isoformat()
        cfg.last_result_json = res_json
        cfg.save(update_fields=["last_result_json"])
    else:
        return JsonResponse({"ok": False, "error": "Unbekannte Aktion."}, status=400)
    return JsonResponse({"ok": True, "unread_errors": _get_unread_log_errors(cfg)})
