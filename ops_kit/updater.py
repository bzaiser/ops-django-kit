from datetime import timedelta
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import urllib.request

from django.conf import settings
from django.core.management import call_command
from django.utils import timezone

from .models import UpdateSettings, log_audit
from .runtime import (
    CORE_PROTECTED_KITS,
    add_runtime_kit,
    disable_runtime_kit,
    get_kit_target_dir,
    load_disabled_kits,
    load_runtime_kits,
    read_kit_commits,
    remove_kit_commit,
    write_kit_commits,
)

KIT_GITHUB_REPOS = {
    "design_studio": "bzaiser/django-design-studio",
    "domain_kit": "bzaiser/domain-django-kit",
    "auth_kit": "bzaiser/auth-django-kit",
    "notify_kit": "bzaiser/notify-django-kit",
    "cal_kit": "bzaiser/cal-django-kit",
    "list_kit": "bzaiser/list-django-kit",
    "site_kit": "bzaiser/site-django-kit",
    "finance_kit": "bzaiser/finance-django-kit",
    "commerce_kit": "bzaiser/commerce-django-kit",
    "community_kit": "bzaiser/community-django-kit",
    "grid_kit": "bzaiser/grid-django-kit",
    "language_kit": "bzaiser/language-django-kit",
    "seed_kit": "bzaiser/seed-django-kit",
    "ops_kit": "bzaiser/ops-django-kit",
}


def is_desktop_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def get_local_app_version() -> str:
    base_dir = Path(getattr(settings, "BASE_DIR", "."))
    vfile = base_dir / "VERSION"
    if vfile.exists():
        try:
            return vfile.read_text(encoding="utf-8").strip()
        except Exception:
            pass
    return ""


def _read_git_head_sha(base_dir: Path) -> str:
    """Read HEAD commit SHA directly from .git/HEAD without needing the git binary."""
    git_dir = base_dir / ".git"
    head_file = git_dir / "HEAD"
    if not head_file.is_file():
        return ""
    try:
        head = head_file.read_text(encoding="utf-8", errors="ignore").strip()
        if head.startswith("ref:"):
            ref = head.split(":", 1)[1].strip()
            ref_file = git_dir / ref
            if ref_file.is_file():
                sha = ref_file.read_text(encoding="utf-8", errors="ignore").strip()
                return sha[:12] if sha else ""
            packed = git_dir / "packed-refs"
            if packed.is_file():
                for line in packed.read_text(encoding="utf-8", errors="ignore").splitlines():
                    if line.startswith("#") or line.startswith("^") or " " not in line:
                        continue
                    sha, name = line.split(" ", 1)
                    if name.strip() == ref and sha:
                        return sha[:12]
            return ""
        if len(head) >= 7 and all(c in "0123456789abcdefABCDEF" for c in head[:7]):
            return head[:12]
    except Exception:
        pass
    return ""


def _extract_sha_from_version(version_str: str) -> str:
    """Extract commit hash from git describe VERSION string (e.g. v2.0.0-72-g2c97225 -> 2c97225)."""
    import re
    s = (version_str or "").strip()
    if not s:
        return ""
    m = re.search(r"-g([0-9a-fA-F]{7,40})$", s)
    if m:
        return m.group(1)[:12].lower()
    if re.fullmatch(r"[0-9a-fA-F]{7,40}", s):
        return s[:12].lower()
    return ""


def get_local_app_commit() -> str:
    base_dir = Path(getattr(settings, "BASE_DIR", "."))
    if (base_dir / ".git").exists():
        try:
            proc = subprocess.run(
                ["git", "-c", "safe.directory=*", "rev-parse", "HEAD"],
                cwd=str(base_dir),
                capture_output=True,
                text=True,
                timeout=3,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                return proc.stdout.strip()[:12]
        except Exception:
            pass
        sha = _read_git_head_sha(base_dir)
        if sha:
            return sha
    return _extract_sha_from_version(get_local_app_version())


def _update_progress(cfg: UpdateSettings, message: str, status: str = "running"):
    try:
        cfg.last_status = status
        lines = (cfg.last_log or "").splitlines()
        if not any(message == l for l in lines):
            cfg.last_log = ((cfg.last_log + "\n" if cfg.last_log else "") + message)[-4000:]
        cfg.save(update_fields=["last_status", "last_log"])
    except Exception:
        pass


def _default_fetch_json(url: str, timeout: int = 4) -> dict:
    import os
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "ops-django-kit-updater/1.0",
    }
    token = (os.environ.get("OPS_GITHUB_TOKEN") or os.environ.get("GITHUB_TOKEN") or "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _fetch_remote_head_sha(repo: str, timeout: int = 8) -> str:
    """Read main HEAD SHA via `git ls-remote` (no API rate limit) with GitHub REST API fallback."""
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    try:
        proc = subprocess.run(
            ["git", "-c", "safe.directory=*", "ls-remote", f"https://github.com/{repo}.git", "refs/heads/main"],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=True,
            env=env,
        )
        line = (proc.stdout or "").strip().splitlines()
        if line:
            return line[0].split()[0][:12]
    except Exception:
        pass
    try:
        data = _default_fetch_json(f"https://api.github.com/repos/{repo}/commits/main", timeout=timeout)
        sha = str(data.get("sha") or "")[:12]
        if sha:
            return sha
    except Exception:
        pass
    return ""


def should_run_startup_check(cfg: UpdateSettings) -> bool:
    if not cfg.enabled or not cfg.check_on_startup:
        return False
    if not cfg.last_checked_at:
        return True
    interval = max(1, int(cfg.check_interval_hours or 24))
    return timezone.now() >= cfg.last_checked_at + timedelta(hours=interval)


def get_protected_kits() -> set[str]:
    extra = getattr(settings, "OPS_REQUIRED_KITS", ()) or ()
    return set(CORE_PROTECTED_KITS) | {str(k).strip() for k in extra if str(k).strip()}


def active_kit_repos() -> list[tuple[str, str]]:
    base_dir = Path(getattr(settings, "BASE_DIR", "."))
    disabled = set(load_disabled_kits(base_dir)) - get_protected_kits()
    installed = (
        _installed_apps_from_disk()
        | set(getattr(settings, "INSTALLED_APPS", []))
        | set(load_runtime_kits(base_dir))
    ) - disabled
    return [(k, repo) for k, repo in KIT_GITHUB_REPOS.items() if k in installed]


KIT_METADATA = {
    "design_studio": ("Design Studio", ""),
    "domain_kit": ("Stammdaten / Domain Kit", 'path("domain/", include("domain_kit.urls")),'),
    "auth_kit": ("Auth / Profil Kit", 'path("accounts/", include("auth_kit.urls")),'),
    "notify_kit": ("Benachrichtigungen", 'path("notifications/", include("notify_kit.urls")),'),
    "cal_kit": ("Kalender", 'path("calendar/", include("cal_kit.urls")),'),
    "list_kit": ("Listen & Builder", 'path("lists/", include("list_kit.urls")),'),
    "site_kit": ("Öffentliche Webseite", 'path("", include("site_kit.urls")),'),
    "commerce_kit": ("Produkte, Lager, Produktion & Shop", 'path("commerce/", include("commerce_kit.urls")),'),
    "community_kit": ("Community, Feed & Profile", 'path("community/", include("community_kit.urls")),'),
    "grid_kit": ("DataGrid-Tabellen", ""),
    "language_kit": ("Mehrsprachigkeit (5 Sprachen & i18n)", 'path("i18n/", include("language_kit.urls")),'),
    "seed_kit": ("Demo-Daten Seeder", ""),
    "ops_kit": ("Ops & Auto-Updates", 'path("ops/", include("ops_kit.urls")),'),
}


def _installed_apps_from_disk() -> set[str]:
    """Read INSTALLED_APPS from the project's settings.py on disk (not in-memory Django settings)."""
    import re
    base_dir = Path(getattr(settings, "BASE_DIR", "."))
    settings_mod = getattr(settings, "SETTINGS_MODULE", None) or ""
    if settings_mod:
        settings_path = base_dir.joinpath(*settings_mod.split(".")).with_suffix(".py")
    else:
        settings_path = base_dir / "config" / "settings.py"
    if not settings_path.exists():
        # fallback to glob
        candidates = list(base_dir.rglob("settings.py"))
        settings_path = candidates[0] if candidates else None
    if not settings_path or not settings_path.exists():
        return set()
    txt = settings_path.read_text(encoding="utf-8")
    # Extract all quoted strings inside INSTALLED_APPS = [ ... ]
    m = re.search(r"INSTALLED_APPS\s*=\s*\[([\s\S]*?)\]", txt)
    if not m:
        return set()
    block = m.group(1)
    return set(re.findall(r"""['"]([^'"]+)['"]""", block))


def get_optional_kits_catalog() -> list[dict]:
    base_dir = Path(getattr(settings, "BASE_DIR", "."))
    disabled = set(load_disabled_kits(base_dir)) - get_protected_kits()
    installed_apps = (
        _installed_apps_from_disk()
        | set(getattr(settings, "INSTALLED_APPS", []))
        | set(load_runtime_kits(base_dir))
    ) - disabled
    catalog = []
    for key, repo in KIT_GITHUB_REPOS.items():
        if key in installed_apps:
            continue
        label, url_snippet = KIT_METADATA.get(key, (key, ""))
        pip_installed = importlib.util.find_spec(key) is not None
        catalog.append({
            "key": key,
            "label": label,
            "repo": repo,
            "pip_installed": pip_installed,
            "url_snippet": url_snippet,
            "was_disabled": key in disabled,
        })
    return catalog


def _project_uses_runtime_kits(settings_path: Path) -> bool:
    if not settings_path or not settings_path.exists():
        return False
    try:
        return "apply_runtime_installed_apps" in settings_path.read_text(encoding="utf-8")
    except Exception:
        return False


def _auto_wire_kit_in_project(kit_key: str, url_snippet: str) -> list[str]:
    """Persistently enable kit_key.

    If the project uses ops_kit.runtime (apply_runtime_installed_apps), register
    the kit in data/installed_kits.json without touching tracked settings.py/urls.py.
    Otherwise fall back to safe legacy editing of settings.py and urls.py.
    """
    import os
    import re
    notes = []
    base_dir = Path(getattr(settings, "BASE_DIR", "."))
    settings_mod = getattr(settings, "SETTINGS_MODULE", None) or os.environ.get("DJANGO_SETTINGS_MODULE", "") or ""
    if settings_mod:
        settings_path = base_dir.joinpath(*settings_mod.split(".")).with_suffix(".py")
    else:
        settings_path = base_dir / "config" / "settings.py"
    if not settings_path.exists():
        candidates = list(base_dir.rglob("settings.py"))
        if candidates:
            settings_path = candidates[0]

    if _project_uses_runtime_kits(settings_path):
        if add_runtime_kit(kit_key, base_dir):
            notes.append(f"data/installed_kits.json: '{kit_key}' persistent aktiviert (settings.py bleibt unverändert).")
        return notes

    root_urlconf = str(getattr(settings, "ROOT_URLCONF", "") or "")
    if root_urlconf:
        urls_path = base_dir.joinpath(*root_urlconf.split(".")).with_suffix(".py")
    else:
        urls_path = base_dir / "config" / "urls.py"
    if not urls_path.exists():
        candidates = list(base_dir.rglob("urls.py"))
        if candidates:
            urls_path = candidates[0]

    if settings_path.exists():
        txt = settings_path.read_text(encoding="utf-8")
        if f'"{kit_key}"' not in txt and f"'{kit_key}'" not in txt:
            m = re.search(r"(INSTALLED_APPS\s*=\s*\[[\s\S]*?)(\n\])", txt)
            if m:
                new_txt = txt[:m.end(1)] + f'\n    "{kit_key}",' + txt[m.start(2):]
                settings_path.write_text(new_txt, encoding="utf-8")
                notes.append(f"settings.py: '{kit_key}' zu INSTALLED_APPS hinzugefügt.")

    if url_snippet and urls_path.exists():
        utxt = urls_path.read_text(encoding="utf-8")
        if f"{kit_key}.urls" not in utxt:
            if "include" not in utxt and "from django.urls import" in utxt:
                utxt = re.sub(r"from django\.urls import ([^\n]+)", lambda r: f"from django.urls import include, {r.group(1)}", utxt, count=1)
            # Insert before root catchall (e.g. path('', ...)) if present so kit prefix routes take precedence
            m_catchall = re.search(r"(\n\s*(?:re_)?path\(\s*['\"]['\"],)", utxt)
            if m_catchall:
                insert_pos = m_catchall.start(1)
                new_utxt = utxt[:insert_pos] + f"\n    {url_snippet}" + utxt[insert_pos:]
                urls_path.write_text(new_utxt, encoding="utf-8")
                notes.append(f"urls.py: {url_snippet} hinzugefügt.")
            else:
                m = re.search(r"(urlpatterns\s*=\s*\[[\s\S]*?)(\n\])", utxt)
                if m:
                    new_utxt = utxt[:m.end(1)] + f"\n    {url_snippet}" + utxt[m.start(2):]
                    urls_path.write_text(new_utxt, encoding="utf-8")
                    notes.append(f"urls.py: {url_snippet} hinzugefügt.")

    if kit_key == "domain_kit" and settings_path.exists():
        stxt = settings_path.read_text(encoding="utf-8")
        if "DESIGN_STUDIO_MENU_ITEMS" in stxt and "domain_kit:" not in stxt:
            domain_menu = """    {"id": "master_data", "url_name": "domain_kit:settings", "match_urls": ["settings"], "default_label": "Stammdaten", "icon": "bi-tags", "zone": "main", "display": "icon_text", "visible": True, "order": 10},
    {"id": "persons", "url_name": "domain_kit:persons", "match_urls": ["persons"], "default_label": "Personen", "icon": "bi-people", "zone": "main", "display": "icon_text", "visible": True, "order": 11},
    {"id": "assets", "url_name": "domain_kit:assets", "match_urls": ["assets"], "default_label": "Assets", "icon": "bi-boxes", "zone": "main", "display": "icon_text", "visible": True, "order": 12},
    {"id": "documents", "url_name": "domain_kit:documents", "match_urls": ["documents"], "default_label": "Dokumente", "icon": "bi-folder2-open", "zone": "main", "display": "icon_text", "visible": True, "order": 13},
    {"id": "search", "url_name": "domain_kit:search", "match_urls": ["search"], "default_label": "Suche", "icon": "bi-search", "zone": "main", "display": "icon_text", "visible": True, "order": 14},"""
            m_menu = re.search(r"(DESIGN_STUDIO_MENU_ITEMS\s*=\s*\[[\s\S]*?)(\n\])", stxt)
            if m_menu:
                new_stxt = stxt[:m_menu.end(1)] + "\n" + domain_menu + stxt[m_menu.start(2):]
                settings_path.write_text(new_stxt, encoding="utf-8")
                notes.append("settings.py: Domain-Kit Menüeinträge zu DESIGN_STUDIO_MENU_ITEMS hinzugefügt.")
    return notes


def _clear_template_caches():
    try:
        from django.template import engines
        for eng in engines.all():
            loader = getattr(getattr(eng, "engine", None), "template_loaders", None)
            if not loader:
                continue
            for ldr in loader:
                if hasattr(ldr, "reset"):
                    ldr.reset()
    except Exception:
        pass


def _append_restart_log(line: str):
    try:
        c = UpdateSettings.get_solo()
        c.last_log = f"{c.last_log}\n{line}"[-4000:]
        c.save(update_fields=["last_log"])
    except Exception:
        pass


def restart_server_or_container(delay_seconds: float = 1.5):
    """Gracefully restart web container or Gunicorn master so newly installed
    kits, settings, and code changes take full effect."""
    import signal
    import threading
    import time

    _clear_template_caches()
    is_docker = (
        Path("/.dockerenv").exists()
        or Path("/opt/ds-pkg").exists()
        or bool(os.environ.get("RUNNING_IN_DOCKER"))
    )
    pid = os.getpid()
    ppid = os.getppid()
    uid = getattr(os, "getuid", lambda: -1)()
    euid = getattr(os, "geteuid", lambda: -1)()
    pid1_cmd = ""
    try:
        raw1 = Path("/proc/1/cmdline").read_bytes()
        pid1_cmd = raw1.replace(b"\x00", b" ").decode("utf-8", errors="ignore").strip()[:120]
    except Exception:
        pass
    _append_restart_log(
        f"Restart-Protokoll: is_docker={is_docker}, pid={pid}, ppid={ppid}, uid={uid}, euid={euid}, pid1='{pid1_cmd}'"
    )

    def _do_restart():
        time.sleep(delay_seconds)
        if is_docker:
            if ppid > 1:
                try:
                    _append_restart_log(f"Restart-Signal: SIGTERM -> ppid={ppid}")
                    if hasattr(signal, "SIGTERM"):
                        os.kill(ppid, signal.SIGTERM)
                    time.sleep(1.5)
                    if hasattr(signal, "SIGKILL"):
                        os.kill(ppid, signal.SIGKILL)
                except Exception as exc:
                    _append_restart_log(f"Restart-Fehler ppid={ppid}: {exc}")
            try:
                _append_restart_log("Restart-Signal: SIGTERM -> pid=1")
                if hasattr(signal, "SIGTERM"):
                    os.kill(1, signal.SIGTERM)
                time.sleep(1.0)
                if hasattr(signal, "SIGKILL"):
                    os.kill(1, signal.SIGKILL)
            except Exception as exc:
                _append_restart_log(f"Restart-Fehler pid=1: {exc}")
            if "test" not in sys.argv and not os.environ.get("PYTEST_CURRENT_TEST"):
                os._exit(0)
            return
        if ppid >= 1 and hasattr(signal, "SIGHUP"):
            try:
                _append_restart_log(f"Restart-Signal: SIGHUP -> ppid={ppid}")
                os.kill(ppid, signal.SIGHUP)
            except Exception as exc:
                _append_restart_log(f"Restart-Fehler SIGHUP ppid={ppid}: {exc}")

    t = threading.Thread(target=_do_restart, daemon=True)
    t.start()


def ensure_kit_external_dependencies(target_dir: str | None = None, log_buf=None) -> list[str]:
    """Install missing third-party dependencies declared in installed kit metadata
    while skipping Django core and the Baukasten kits themselves (since kits use --no-deps)."""
    if is_desktop_frozen():
        return []
    import importlib.metadata
    import re

    skip_norms = {"django", "asgiref", "sqlparse", "tzdata", ""}
    kit_norms = {re.sub(r"[-_.]+", "-", repo.split("/")[-1]).lower() for repo in KIT_GITHUB_REPOS.values()}
    missing: dict[str, str] = {}

    for _key, repo in KIT_GITHUB_REPOS.items():
        dist_name = repo.split("/")[-1]
        try:
            reqs = importlib.metadata.requires(dist_name) or []
        except importlib.metadata.PackageNotFoundError:
            continue
        for req_str in reqs:
            if ";" in req_str and "extra" in req_str.split(";", 1)[1]:
                continue
            req_spec = req_str.split(";", 1)[0].strip()
            if not req_spec:
                continue
            pkg_name = re.split(r"[<>=!~\[;\s]", req_spec, 1)[0].strip()
            norm = re.sub(r"[-_.]+", "-", pkg_name).lower()
            if norm in skip_norms or norm in kit_norms:
                continue
            try:
                importlib.metadata.distribution(pkg_name)
            except importlib.metadata.PackageNotFoundError:
                missing.setdefault(norm, req_spec)

    if not missing:
        return []

    specs = list(missing.values())
    cmd = [sys.executable, "-m", "pip", "install", "--no-cache-dir", "--root-user-action=ignore"]
    eff_target = target_dir if target_dir is not None else get_kit_target_dir()
    if eff_target:
        cmd.extend(["--target", eff_target])
    cmd.extend(specs)
    try:
        proc = subprocess.run(cmd, check=True, stdin=subprocess.DEVNULL, timeout=180, capture_output=True, text=True)
        if log_buf is not None:
            log_buf.write(f"Kit-Abhängigkeiten installiert: {', '.join(specs)}\n")
            if proc.stdout:
                log_buf.write(proc.stdout + "\n")
    except Exception as exc:
        if log_buf is not None:
            log_buf.write(f"Kit-Abhängigkeiten Warnung ({', '.join(specs)}): {exc}\n")
    return specs


def install_kit_package(kit_key: str, user=None, reload_gunicorn: bool = True, profile: str = "all") -> str:
    if kit_key not in KIT_GITHUB_REPOS:
        raise ValueError(f"Unbekanntes Kit: {kit_key}")
    if is_desktop_frozen():
        return "Desktop-Modus (.exe): Nachinstallation im Bundle nicht unterstützt."
    import os
    cfg = UpdateSettings.get_solo()
    _update_progress(cfg, f"▶ [1/3] Lade Paket '{kit_key}' von GitHub herunter...")

    repo = KIT_GITHUB_REPOS[kit_key]
    zip_url = f"https://github.com/{repo}/archive/refs/heads/main.zip"
    cmd = [sys.executable, "-m", "pip", "install", "--upgrade", "--force-reinstall", "--no-deps", "--no-cache-dir"]
    target_dir = get_kit_target_dir()
    if target_dir:
        cmd.extend(["--target", target_dir])
    cmd.append(zip_url)
    proc = subprocess.run(cmd, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=180, check=True)
    out = (proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")
    import io
    dep_buf = io.StringIO()
    ensure_kit_external_dependencies(target_dir=target_dir, log_buf=dep_buf)
    if dep_buf.getvalue():
        out += "\n" + dep_buf.getvalue()

    base_dir = Path(getattr(settings, "BASE_DIR", "."))
    remote_sha = _fetch_remote_head_sha(repo)
    if remote_sha:
        write_kit_commits({kit_key: remote_sha}, base_dir)
        known = dict(cfg.installed_commits_json or {})
        known[kit_key] = remote_sha
        cfg.installed_commits_json = known
        cfg.save(update_fields=["installed_commits_json"])

    _update_progress(cfg, f"▶ [2/3] Konfiguriere '{kit_key}' und führe Migrationen aus...")
    _, url_snippet = KIT_METADATA.get(kit_key, (kit_key, ""))
    try:
        wire_notes = _auto_wire_kit_in_project(kit_key, url_snippet)
        if wire_notes:
            out += "\n" + "\n".join(wire_notes)
    except Exception as exc:
        out += f"\nAuto-Aktivierung Warnung: {exc}"

    manage_py = base_dir / "manage.py"
    if manage_py.exists():
        has_migrate_all = (base_dir / "core" / "management" / "commands" / "migrate_all.py").exists()
        mig_subcommand = "migrate_all" if has_migrate_all else "migrate"
        for mcmd in (
            [sys.executable, str(manage_py), mig_subcommand] if mig_subcommand == "migrate_all" else [sys.executable, str(manage_py), mig_subcommand, "--noinput"],
            [sys.executable, str(manage_py), "collectstatic", "--clear", "--noinput"],
        ):
            try:
                mp = subprocess.run(mcmd, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=180)
                if mp.stdout:
                    out += "\n" + mp.stdout
                if mp.stderr:
                    out += "\n" + mp.stderr
            except Exception as exc:
                out += f"\n{mcmd[2]} Hinweis: {exc}"

        if kit_key == "domain_kit" and profile:
            profile_code = (
                "from domain_kit.models import DomainModuleSettings; "
                f"DomainModuleSettings.get_solo().apply_profile({repr(profile)}); "
                "try:\n"
                "    from core.models import Tenant\n"
                "    from core.router import register_tenant_db, set_active_tenant\n"
                "    for t in Tenant.objects.using('default').all():\n"
                "        register_tenant_db(t.slug); set_active_tenant(t.slug)\n"
                f"        DomainModuleSettings.get_solo().apply_profile({repr(profile)})\n"
                "except Exception:\n"
                "    pass"
            )
            try:
                subprocess.run([sys.executable, str(manage_py), "shell", "-c", profile_code], capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=45)
                out += f"\nDomain-Kit Profil '{profile}' angewendet."
            except Exception as exc:
                out += f"\nDomain-Kit Profil Hinweis: {exc}"

    _update_progress(cfg, f"▶ [3/3] Installation von '{kit_key}' abgeschlossen! Starte Server neu...")
    cfg = UpdateSettings.get_solo()
    cfg.last_status = "updated"
    cfg.last_log = f"{cfg.last_log}\n\nDetail-Protokoll:\n{out}"[-4000:]
    cfg.save(update_fields=["last_status", "last_log"])
    log_audit(user, "KIT_INSTALLED", target=kit_key, details=out[:500])

    if reload_gunicorn:
        restart_server_or_container()
    return out


def remove_kit_package(kit_key: str, purge_db: bool = False, user=None, reload_gunicorn: bool = True) -> str:
    """Persistently deactivate/remove an optional Baukasten kit via data/installed_kits.json."""
    if kit_key not in KIT_GITHUB_REPOS:
        raise ValueError(f"Unbekanntes Kit: {kit_key}")
    protected = get_protected_kits()
    if kit_key in protected:
        raise ValueError(f"Basis-Kit '{kit_key}' kann nicht entfernt werden.")
    if is_desktop_frozen():
        return "Desktop-Modus (.exe): Entfernen im Bundle nicht unterstützt."

    base_dir = Path(getattr(settings, "BASE_DIR", "."))
    cfg = UpdateSettings.get_solo()
    notes: list[str] = []

    if purge_db:
        _update_progress(cfg, f"▶ [1/2] Entferne Datenbank-Tabellen von '{kit_key}' (migrate zero)...")
        manage_py = base_dir / "manage.py"
        if manage_py.exists():
            purge_code = (
                "from django.core.management import call_command\n"
                f"call_command('migrate', {repr(kit_key)}, 'zero', database='default', interactive=False)\n"
                "try:\n"
                "    from core.models import Tenant\n"
                "    from core.router import register_tenant_db\n"
                "    for t in Tenant.objects.using('default').all():\n"
                "        db = register_tenant_db(t.slug)\n"
                f"        call_command('migrate', {repr(kit_key)}, 'zero', database=db, interactive=False)\n"
                "except Exception:\n"
                "    pass\n"
            )
            try:
                proc = subprocess.run(
                    [sys.executable, str(manage_py), "shell", "-c", purge_code],
                    capture_output=True,
                    text=True,
                    stdin=subprocess.DEVNULL,
                    timeout=120,
                )
                if proc.stdout:
                    notes.append(proc.stdout.strip())
                if proc.stderr:
                    notes.append(proc.stderr.strip())
            except Exception as exc:
                notes.append(f"DB-Cleanup Hinweis: {exc}")

    _update_progress(cfg, f"▶ [2/2] Deaktiviere '{kit_key}' persistent in data/installed_kits.json...")
    disable_runtime_kit(kit_key, base_dir, protected=protected)
    remove_kit_commit(kit_key, base_dir)
    notes.append(f"'{kit_key}' in data/installed_kits.json deaktiviert (settings.py bleibt unverändert).")

    cfg = UpdateSettings.get_solo()
    known = dict(cfg.installed_commits_json or {})
    known.pop(kit_key, None)
    cfg.installed_commits_json = known
    if isinstance(cfg.last_result_json, dict):
        items = [i for i in (cfg.last_result_json.get("items") or []) if i.get("key") != kit_key]
        cfg.last_result_json["items"] = items
        cfg.last_result_json["has_updates"] = any(i.get("update_available") for i in items)
    cfg.last_status = "updated"
    out = "\n".join(n for n in notes if n)
    cfg.last_log = f"Kit '{kit_key}' entfernt. Server startet neu...\n{out}"[-4000:]
    cfg.save(update_fields=["installed_commits_json", "last_result_json", "last_status", "last_log"])
    log_audit(user, "KIT_REMOVED", target=kit_key, details=f"purge_db={purge_db}; {out[:400]}")

    if reload_gunicorn:
        restart_server_or_container()
    return out


def check_github_updates(cfg: UpdateSettings | None = None, force: bool = False, fetch_json=None) -> dict:
    cfg = cfg or UpdateSettings.get_solo()
    if not force and not cfg.enabled:
        return cfg.last_result_json or {"status": "disabled", "items": [], "has_updates": False}

    fetcher = fetch_json or _default_fetch_json
    base_dir = Path(getattr(settings, "BASE_DIR", "."))
    known = dict(cfg.installed_commits_json or {})
    # Container-wide commit store takes precedence so CLI/update-fast and all tenants stay in sync
    for k, sha in read_kit_commits(base_dir).items():
        if sha:
            known[k] = sha
    items = []
    has_updates = False
    errors = []

    for key, repo in active_kit_repos():
        url = f"https://api.github.com/repos/{repo}/commits/main"
        try:
            remote_sha = ""
            commit_msg = ""
            full_msg = ""
            try:
                data = fetcher(url)
                remote_sha = str(data.get("sha") or "")[:12]
                full_msg = str((data.get("commit") or {}).get("message") or "").strip()
                commit_msg = full_msg.splitlines()[0][:120] if full_msg else ""
            except Exception:
                if fetch_json is not None:
                    raise
            if not remote_sha and fetch_json is None:
                remote_sha = _fetch_remote_head_sha(repo)
            local_sha = str(known.get(key) or "")[:12]
            if not local_sha and remote_sha:
                # Unbekannter lokaler Stand (z. B. frisches Volume / älteres Image): nicht blind als aktuell markieren!
                update_avail = True
                if not commit_msg:
                    commit_msg = "Lokaler Stand unbekannt — Sync empfohlen"
            else:
                update_avail = bool(remote_sha and local_sha and remote_sha != local_sha)
            if update_avail:
                has_updates = True
            items.append({
                "key": key,
                "repo": repo,
                "kind": "kit",
                "local": local_sha or "unbekannt",
                "remote": remote_sha,
                "message": commit_msg,
                "full_message": full_msg,
                "update_available": update_avail,
                "url": f"https://github.com/{repo}",
            })
        except Exception as exc:
            errors.append(f"{key}: {exc}")
            items.append({
                "key": key,
                "repo": repo,
                "kind": "kit",
                "local": str(known.get(key) or "")[:12],
                "remote": "",
                "message": f"Prüfung fehlgeschlagen: {exc}",
                "update_available": False,
                "url": f"https://github.com/{repo}",
            })

    app_repo = (cfg.github_repo or "").strip().strip("/")
    if app_repo and "/" in app_repo:
        local_ver = get_local_app_version()
        local_git_head = get_local_app_commit()
        rel_info = {
            "key": "app",
            "repo": app_repo,
            "kind": "app",
            "local": local_git_head or local_ver or str(known.get("app") or "")[:12],
            "remote": "",
            "message": "",
            "update_available": False,
            "url": f"https://github.com/{app_repo}/releases",
            "download_url": "",
        }
        if is_desktop_frozen():
            try:
                rel = fetcher(f"https://api.github.com/repos/{app_repo}/releases/latest")
                tag = str(rel.get("tag_name") or "").strip()
                assets = rel.get("assets") or []
                dl_url = str(assets[0].get("browser_download_url") or "") if assets else str(rel.get("html_url") or "")
                rel_info["remote"] = tag
                rel_info["url"] = str(rel.get("html_url") or rel_info["url"])
                rel_info["download_url"] = dl_url
                rel_info["message"] = str(rel.get("name") or tag)[:90]
                if tag and local_ver and tag.lstrip("v") != local_ver.lstrip("v"):
                    rel_info["update_available"] = True
                    has_updates = True
            except Exception as exc:
                errors.append(f"app: {exc}")
                err_hint = f"Prüfung fehlgeschlagen ({exc}) — bei privatem Repo/Rate-Limit OPS_GITHUB_TOKEN in .env setzen"
                rel_info["message"] = err_hint[:120]
                rel_info["full_message"] = err_hint
        else:
            try:
                rsha = ""
                cmsg = ""
                full_cmsg = ""
                try:
                    cdata = fetcher(f"https://api.github.com/repos/{app_repo}/commits/main")
                    rsha = str(cdata.get("sha") or "")[:12]
                    full_cmsg = str((cdata.get("commit") or {}).get("message") or "").strip()
                    cmsg = full_cmsg.splitlines()[0][:120] if full_cmsg else ""
                except Exception:
                    if fetch_json is not None:
                        raise
                if not rsha and fetch_json is None:
                    rsha = _fetch_remote_head_sha(app_repo)
                lsha = local_git_head or str(known.get("app") or "")[:12]
                if not lsha and rsha:
                    known["app"] = rsha
                    lsha = rsha
                elif local_git_head:
                    known["app"] = local_git_head
                    lsha = local_git_head
                rel_info["local"] = lsha
                rel_info["remote"] = rsha
                rel_info["url"] = f"https://github.com/{app_repo}"
                rel_info["message"] = cmsg
                rel_info["full_message"] = full_cmsg
                if rsha and lsha and not (rsha.startswith(lsha) or lsha.startswith(rsha)):
                    rel_info["update_available"] = True
                    has_updates = True
            except Exception as exc:
                errors.append(f"app: {exc}")
                err_hint = f"Prüfung fehlgeschlagen ({exc}) — bei privatem Repo/Rate-Limit OPS_GITHUB_TOKEN in .env setzen"
                rel_info["message"] = err_hint[:120]
                rel_info["full_message"] = err_hint
        items.insert(0, rel_info)

    result = {
        "has_updates": has_updates,
        "desktop": is_desktop_frozen(),
        "items": items,
        "errors": errors,
    }
    cfg.installed_commits_json = known
    cfg.last_checked_at = timezone.now()
    cfg.last_status = "error" if (errors and not items) else ("update_available" if has_updates else "ok")
    cfg.last_result_json = result
    cfg.save()

    if has_updates:
        updated_names = [i.get("key") for i in items if i.get("update_available")]
        _notify_staff_topic(
            topic="ops.update_available",
            title="GitHub-Updates verfügbar",
            message=f"Neue Versionen gefunden für: {', '.join(updated_names)}",
            level="info",
        )
    else:
        _resolve_staff_topic("ops.update_available")
    if errors:
        _notify_staff_topic(
            topic="ops.update_error",
            title="Update-Prüfung fehlgeschlagen",
            message="; ".join(errors)[:400],
            level="danger",
        )
    else:
        _resolve_staff_topic("ops.update_error")

    try:
        from .backup_service import is_backup_due, start_background_backup
        if is_backup_due(cfg):
            start_background_backup(cfg)
    except Exception:
        pass

    return result


def _notify_staff_topic(topic: str, title: str, message: str, level: str = "info", link: str = "/ops/updates/"):
    try:
        from django.contrib.auth import get_user_model
        from notify_kit.models import Notification
        from notify_kit.services import send_notification
    except Exception:
        return
    User = get_user_model()
    for staff_user in User.objects.filter(is_active=True, is_staff=True):
        if Notification.objects.filter(user=staff_user, topic=topic, title=title, is_read=False).exists():
            continue
        try:
            send_notification(user=staff_user, title=title, message=message, level=level, link=link, topic=topic)
        except Exception:
            pass


def _resolve_staff_topic(topic: str):
    try:
        from notify_kit.models import Notification
        Notification.objects.filter(topic=topic, is_read=False).update(is_read=True)
    except Exception:
        pass


def _is_editable_kit(kit_key: str) -> bool:
    try:
        spec = importlib.util.find_spec(kit_key)
        origin = getattr(spec, "origin", None) if spec else None
        if not origin:
            return False
        norm = origin.replace("\\", "/").lower()
        return ("/site-packages/" not in norm) and ("/dist-packages/" not in norm) and ("/opt/ds-pkg/" not in norm)
    except Exception:
        return False


def apply_nas_updates(cfg: UpdateSettings | None = None, reload_gunicorn: bool = True, user=None) -> str:
    cfg = cfg or UpdateSettings.get_solo()
    if is_desktop_frozen():
        return "Desktop-Modus (.exe): Bitte Release über den Download-Link installieren."

    import io
    import os
    buf = io.StringIO()
    base_dir = Path(getattr(settings, "BASE_DIR", "."))
    items = (cfg.last_result_json or {}).get("items") or []

    if getattr(cfg, "backup_before_update", True):
        try:
            from .backup_service import run_sync_backup
            _update_progress(cfg, "▶ Erstelle Datensicherung vor Update...")
            _fp, bname, bsize = run_sync_backup(cfg)
            buf.write(f"Pre-Update-Backup: {bname} ({bsize:.2f} MB)\n")
        except Exception as exc:
            buf.write(f"Pre-Update-Backup Warnung: {exc}\n")

    # 1. Update app repo if .git exists and update_available
    app_update_error = False
    app_item = next((i for i in items if i.get("kind") == "app" and i.get("update_available")), None)
    if app_item and (base_dir / ".git").is_dir():
        _update_progress(cfg, f"▶ [1/4] Führe git pull für {app_item.get('repo', 'App')} aus...")
        try:
            gh_token = (os.environ.get("OPS_GITHUB_TOKEN") or os.environ.get("GITHUB_TOKEN") or "").strip()
            app_repo_slug = (app_item.get("repo") or "").strip().strip("/")
            pull_cmd = (
                ["git", "-c", "safe.directory=*", "pull", "--ff-only", f"https://x-access-token:{gh_token}@github.com/{app_repo_slug}.git", "main"]
                if (gh_token and app_repo_slug and "/" in app_repo_slug)
                else ["git", "-c", "safe.directory=*", "pull", "--ff-only"]
            )
            gproc = subprocess.run(pull_cmd, cwd=str(base_dir), capture_output=True, text=True, timeout=60)
            gout = (gproc.stdout or "") + ("\n" + gproc.stderr if gproc.stderr else "")
            if gh_token:
                gout = gout.replace(gh_token, "***")
            if gproc.returncode != 0:
                app_update_error = True
                if "permission denied" in gout.lower() or "insufficient permission" in gout.lower():
                    gout += "\nHinweis: Dateirechte im Container gehören noch root — bitte einmalig ./docker/update-fast.sh auf dem Server ausführen."
                buf.write(f"App Update (git pull FEHLGESCHLAGEN, Exit {gproc.returncode}):\n{gout}\n")
            else:
                buf.write(f"App Update (git pull):\n{gout}\n")
                local_head = get_local_app_commit()
                if local_head:
                    known = dict(cfg.installed_commits_json or {})
                    known["app"] = local_head
                    cfg.installed_commits_json = known
                    app_item["local"] = local_head
                    app_item["update_available"] = False
        except FileNotFoundError:
            app_update_error = True
            buf.write("App Update fehlgeschlagen: 'git' ist im Container nicht installiert. Bitte Dockerfile um 'git' ergänzen oder ./docker/update-fast.sh auf dem Server ausführen.\n")
        except Exception as exc:
            app_update_error = True
            buf.write(f"App Update Warnung: {exc}\n")
    else:
        _update_progress(cfg, "▶ [1/4] App-Code ist aktuell.")

    outdated = [
        i["key"]
        for i in items
        if i.get("kind") == "kit" and i.get("update_available") and i.get("key") in KIT_GITHUB_REPOS
    ]
    editable_outdated = [k for k in outdated if _is_editable_kit(k)]
    pip_outdated = [k for k in outdated if not _is_editable_kit(k)]
    if editable_outdated:
        buf.write(f"Editable-Kits (lokale Entwicklung, pip-Update übersprungen): {', '.join(editable_outdated)}\n")
    if pip_outdated:
        _update_progress(cfg, f"▶ [2/4] Lade Baukasten-Kits von GitHub ({', '.join(pip_outdated)})...")
        repo_urls = [f"https://github.com/{KIT_GITHUB_REPOS[k]}/archive/refs/heads/main.zip" for k in pip_outdated]
        cmd = [sys.executable, "-m", "pip", "install", "--upgrade", "--force-reinstall", "--no-deps", "--no-cache-dir"]
        target_dir = get_kit_target_dir()
        if target_dir:
            cmd.extend(["--target", target_dir])
        cmd.extend(repo_urls)
        try:
            proc = subprocess.run(cmd, check=True, stdin=subprocess.DEVNULL, timeout=240, capture_output=True, text=True)
            if proc.stdout:
                buf.write(proc.stdout + "\n")
            if proc.stderr:
                buf.write(proc.stderr + "\n")
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError("pip install Timeout (>240s).") from exc
        except subprocess.CalledProcessError as exc:
            err_detail = (getattr(exc, "stderr", None) or getattr(exc, "stdout", None) or "").strip()
            raise RuntimeError(f"pip install fehlgeschlagen (Exit {exc.returncode}): {err_detail}"[:500]) from exc

        if getattr(settings, "STATIC_ROOT", None):
            manage_py_cs = base_dir / "manage.py"
            if manage_py_cs.exists():
                cs = subprocess.run(
                    [sys.executable, str(manage_py_cs), "collectstatic", "--clear", "--noinput"],
                    stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120,
                )
                if cs.stdout:
                    buf.write(cs.stdout + "\n")
                if cs.stderr:
                    buf.write(cs.stderr + "\n")
            else:
                call_command("collectstatic", clear=True, interactive=False, stdout=buf)
    else:
        _update_progress(cfg, "▶ [2/4] Keine Kit-Updates nötig (alle Baukasten-Kits aktuell).")
    ensure_kit_external_dependencies(target_dir=get_kit_target_dir(), log_buf=buf)
    out = buf.getvalue()

    _update_progress(cfg, "▶ [3/4] Führe Datenbank-Migrationen & Asset-Sammlung aus...")
    manage_py = base_dir / "manage.py"
    if manage_py.exists():
        has_migrate_all = (base_dir / "core" / "management" / "commands" / "migrate_all.py").exists()
        mig_cmd = [sys.executable, str(manage_py), "migrate_all"] if has_migrate_all else [sys.executable, str(manage_py), "migrate", "--noinput"]
        try:
            mp = subprocess.run(mig_cmd, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=180)
            if mp.stdout:
                out += "\n" + mp.stdout
            if mp.stderr:
                out += "\n" + mp.stderr
        except Exception as exc:
            out += f"\n{mig_cmd[2]} Hinweis: {exc}"

    known = dict(cfg.installed_commits_json or {})
    updated_kit_commits: dict[str, str] = {}
    pip_outdated_set = set(pip_outdated)
    for item in items:
        k = item.get("key")
        if item.get("kind") == "kit" and k in pip_outdated_set and item.get("remote"):
            known[k] = item["remote"]
            updated_kit_commits[k] = item["remote"]
            item["local"] = item["remote"]
            item["update_available"] = False
    if updated_kit_commits:
        write_kit_commits(updated_kit_commits, base_dir)

    _update_progress(
        cfg,
        "▶ [4/4] Updates mit Warnungen/Fehlern abgeschlossen." if app_update_error else "▶ [4/4] Updates erfolgreich eingespielt! Starte Server neu...",
        status="error" if app_update_error else "updated",
    )
    cfg = UpdateSettings.get_solo()
    cfg.installed_commits_json = known
    cfg.last_status = "error" if app_update_error else "updated"
    cfg.last_log = f"{cfg.last_log}\n\nDetail-Protokoll:\n{out}"[-4000:]
    if isinstance(cfg.last_result_json, dict):
        cfg.last_result_json["has_updates"] = any(i.get("update_available") for i in items)
        cfg.last_result_json["items"] = items
    cfg.save()
    if not any(i.get("update_available") for i in items):
        _resolve_staff_topic("ops.update_available")
    _resolve_staff_topic("ops.update_error")
    log_audit(user, "AUTO_UPDATE_APPLIED", target="all-kits", details=out[:500])

    if reload_gunicorn:
        restart_server_or_container()
    return out
