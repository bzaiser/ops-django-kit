import posixpath

from django.conf import settings
from django.http import HttpResponseForbidden
from django.views.static import serve


def protected_media_serve(request, path=""):
    """
    Reusable media-serving view with permission checks for protected kit folders
    (`finance_kit/receipts/`, `domain_kit/documents/`, `list_kit_docs/`) plus
    `X-Content-Type-Options: nosniff` and SVG/HTML download sandbox headers.
    """
    clean = posixpath.normpath("/" + (path or "")).lstrip("/")
    if clean == "." or clean.startswith(".."):
        return HttpResponseForbidden("Ungültiger Pfad.")

    if clean.startswith("finance_kit/receipts/"):
        if not request.user.is_authenticated:
            return HttpResponseForbidden("Anmeldung erforderlich.")
        try:
            from finance_kit.views import _has_finance_access
            if not _has_finance_access(request.user):
                return HttpResponseForbidden("Kein Zugriff.")
        except Exception:
            if not request.user.is_superuser:
                return HttpResponseForbidden("Kein Zugriff.")

    elif clean.startswith("domain_kit/documents/"):
        is_pub = False
        try:
            from domain_kit.models import Document
            is_pub = Document.objects.filter(file=clean, is_public=True).exists()
        except Exception:
            pass
        if not is_pub:
            if not request.user.is_authenticated:
                return HttpResponseForbidden("Anmeldung erforderlich.")
            try:
                from domain_kit.services import get_module_access
                if get_module_access(request.user, "documents") == "none":
                    return HttpResponseForbidden("Kein Zugriff.")
            except Exception:
                if not request.user.is_superuser:
                    return HttpResponseForbidden("Kein Zugriff.")

    elif clean.startswith("list_kit_docs/"):
        is_pub = False
        try:
            from list_kit.models import EntryDocument
            is_pub = EntryDocument.objects.filter(
                file=clean, is_public=True, entry__visibility="public"
            ).exists()
        except Exception:
            pass
        if not is_pub:
            if not request.user.is_authenticated:
                return HttpResponseForbidden("Anmeldung erforderlich.")
            if not request.user.is_staff:
                try:
                    from list_kit.models import EntryDocument
                    from list_kit.views import _user_can_access_collection
                    doc = (
                        EntryDocument.objects.select_related("entry__collection")
                        .filter(file=clean)
                        .first()
                    )
                    if not doc or not _user_can_access_collection(
                        request.user, doc.entry.collection, write=False
                    ):
                        return HttpResponseForbidden("Kein Zugriff.")
                except Exception:
                    return HttpResponseForbidden("Kein Zugriff.")

    resp = serve(request, path=clean, document_root=settings.MEDIA_ROOT)
    resp["X-Content-Type-Options"] = "nosniff"
    if clean.lower().endswith((".svg", ".html", ".htm", ".xml", ".xhtml")):
        resp["Content-Security-Policy"] = "default-src 'none'; sandbox"
        resp["Content-Disposition"] = f'attachment; filename="{posixpath.basename(clean)}"'
    return resp
