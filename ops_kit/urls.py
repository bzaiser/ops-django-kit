from django.urls import path

from . import views

app_name = "ops_kit"

urlpatterns = [
    path("healthz/", views.healthz_view, name="healthz"),
    path("audit/", views.audit_log_view, name="audit_log"),
    path("updates/", views.updates_view, name="updates"),
    path("backups/", views.backups_view, name="backups"),
    path("backups/start/", views.backup_start_view, name="backup_start"),
    path("backups/status/<str:job_id>/", views.backup_status_view, name="backup_status"),
    path("backups/download/<str:filename>/", views.backup_download_view, name="backup_download"),
    path("backups/cleanup/scan/", views.cleanup_scan_view, name="cleanup_scan"),
    path("backups/cleanup/run/", views.cleanup_run_view, name="cleanup_run"),
    path("diagnostics/json/", views.diagnostics_json_view, name="diagnostics_json"),
    path("diagnostics/test-email/", views.diagnostics_test_email_view, name="diagnostics_test_email"),
    path("logs/json/", views.logs_json_view, name="logs_json"),
    path("logs/action/", views.logs_action_view, name="logs_action"),
    path("status.json", views.status_json_view, name="status_json"),
]
