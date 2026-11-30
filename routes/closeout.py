from flask import Blueprint, request, jsonify, current_app, redirect, make_response, Response, stream_with_context
from flask_cors import cross_origin
from urllib.parse import quote
import os
import requests

from closeout import config
from closeout import labels as file_labels
from closeout.status import get_closeout_status, get_mock_status, row_for_item
from closeout.procore_fetch import (CloseoutFetchError, get_projects, get_file_url, get_file, get_item,
                                    find_file, get_doc_type_labels, get_received_option_ids,
                                    get_current_user_name)
from closeout.procore_write import update_received, plan_received_update

closeout_bp = Blueprint("closeout", __name__)

#mock mode serves the sanitized fixture, for styling the page without Procore.
#OFF unless the server's environment says CLOSEOUT_MOCK_ENABLED=1 — a server
#setting, not anything about the request (the Host header can be spoofed).
#Read per request so tests (and a .env change + restart) take effect.
def _mock_enabled():
    return os.getenv("CLOSEOUT_MOCK_ENABLED") == "1"


#CLOSE-OUT STATUS — read-only. One row per Close Out Documentation item with
#its required / received documents, files (no URLs) and flags.
#Body: {"project_id": ..., "company_id": ... (optional, defaults to DGC), "mock": bool (only if CLOSEOUT_MOCK_ENABLED=1)}
#Auth is the standard flow: sign in via /auth/procore first (session tokens).

@closeout_bp.post("/closeout/status")
@cross_origin(origin=os.getenv("FRONTEND_URL"), supports_credentials=True)
def closeout_status():
    company_id = project_id = None  #so the except blocks can always log them
    try:
        payload = request.get_json(silent=True) or {}
        project_id = payload.get("project_id")
        company_id = payload.get("company_id")

        if payload.get("mock"):
            if not _mock_enabled():
                return jsonify({"error": "Mock mode is turned off on this server."}), 400
            return jsonify(get_mock_status()), 200

        if not project_id:
            return jsonify({"error": "Missing project_id"}), 400

        return jsonify(get_closeout_status(project_id, company_id=company_id)), 200

    except PermissionError as e:
        return jsonify({"error": str(e)}), 401
    except CloseoutFetchError as e:
        current_app.logger.warning("close-out status: %s (company %s, project %s)", e, company_id, project_id)
        return jsonify({"error": str(e)}), 502
    except Exception as e:
        current_app.logger.exception("close-out status failed (company %s, project %s)", company_id, project_id)
        return jsonify({"error": str(e)}), 500


#PROJECT PICKER — every project in the company, active AND inactive.
#[{id, name, number, active}], active first. ?company_id= optional.

@closeout_bp.get("/closeout/projects")
@cross_origin(origin=os.getenv("FRONTEND_URL"), supports_credentials=True)
def closeout_projects():
    company_id = request.args.get("company_id") or config.DEFAULT_COMPANY_ID
    try:
        return jsonify({"company_id": str(company_id), "projects": get_projects(str(company_id))}), 200
    except PermissionError as e:
        return jsonify({"error": str(e)}), 401
    except CloseoutFetchError as e:
        current_app.logger.warning("close-out projects: %s (company %s)", e, company_id)
        return jsonify({"error": str(e)}), 502
    except Exception as e:
        current_app.logger.exception("close-out projects failed (company %s)", company_id)
        return jsonify({"error": str(e)}), 500


#FILE VIEWER — opened by the browser in a new tab (so no x-api-key header; the
#path is exempt from the API-key check in server.py). The gate is the user's
#own Procore session: the item is re-fetched with THEIR tokens, so Procore
#decides whether they may see it. Procore's file links are signed and expire,
#so we never keep them: fetch the item, find the file, redirect, forget.

@closeout_bp.get("/closeout/file/<int:project_id>/<int:item_id>/<int:file_id>")
def closeout_file(project_id, item_id, file_id):
    company_id = request.args.get("company_id") or config.DEFAULT_COMPANY_ID
    try:
        url = get_file_url(str(company_id), project_id, item_id, file_id)
    except PermissionError:
        return _plain("You're not signed in to Procore. Sign in on APM Toolbox, then click the file again.", 401)
    except CloseoutFetchError as e:
        current_app.logger.warning("close-out file: %s (project %s, item %s, file %s)", e, project_id, item_id, file_id)
        return _plain("Procore wouldn't return that item. You may not have access to it.", 502)
    except Exception:
        current_app.logger.exception("close-out file failed (project %s, item %s, file %s)", project_id, item_id, file_id)
        return _plain("Something went wrong opening that file.", 500)

    if not url:
        return _plain("That file isn't on this close-out item anymore. Refresh the tracker.", 404)

    response = redirect(url, code=302)
    #flask's default redirect body repeats the URL in an HTML link — drop it so
    #the signed link exists only in the Location header
    response.set_data(b"")
    #the Location is a signed link: don't let anything cache it or leak it onward
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


def _plain(message, status):
    response = make_response(message, status)
    response.headers["Content-Type"] = "text/plain; charset=utf-8"
    response.headers["Cache-Control"] = "no-store"
    return response


#FILE PREVIEW — the bytes themselves, streamed through us, for the preview
#modal. The page fetch()es this (with x-api-key, so NOT exempt like the
#redirect above) and shows it from a blob, so no Procore URL ever reaches the
#browser. Only PDFs and plain images are served: anything else (html, svg,
#office docs...) gets 415 and the page offers "open in new tab" instead —
#serving arbitrary uploaded content inline would let a sub's file run script.

PREVIEW_TYPES = {
    ".pdf": "application/pdf",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
}


def preview_type(filename, upstream_type):
    #the mime type to serve, or None if this file must not be previewed inline:
    #the extension must be on the list AND storage must agree (or be generic)
    ext = os.path.splitext((filename or "").lower())[1]
    by_ext = PREVIEW_TYPES.get(ext)
    upstream = (upstream_type or "").split(";")[0].strip().lower()
    if by_ext and upstream in (by_ext, "application/octet-stream", "binary/octet-stream", ""):
        return by_ext
    return None


@closeout_bp.get("/closeout/file/<int:project_id>/<int:item_id>/<int:file_id>/content")
@cross_origin(origin=os.getenv("FRONTEND_URL"), supports_credentials=True)
def closeout_file_content(project_id, item_id, file_id):
    company_id = request.args.get("company_id") or config.DEFAULT_COMPANY_ID
    try:
        f = get_file(str(company_id), project_id, item_id, file_id)
    except PermissionError as e:
        return jsonify({"error": str(e)}), 401
    except CloseoutFetchError as e:
        current_app.logger.warning("close-out preview: %s (project %s, item %s, file %s)", e, project_id, item_id, file_id)
        return jsonify({"error": str(e)}), 502
    except Exception as e:
        current_app.logger.exception("close-out preview failed (project %s, item %s, file %s)", project_id, item_id, file_id)
        return jsonify({"error": str(e)}), 500

    if not f or not f.get("url"):
        return jsonify({"error": "That file isn't on this close-out item anymore."}), 404
    filename = f.get("label") or f"file-{file_id}"
    if not PREVIEW_TYPES.get(os.path.splitext(filename.lower())[1]):
        return jsonify({"error": "No preview for this file type.", "previewable": False}), 415

    try:
        #signed link -> storage.procore.com -> S3. no auth header: the signature
        #IS the auth, and our bearer token must never go to S3
        upstream = requests.get(f["url"], stream=True, timeout=(10, 120))
    except requests.RequestException:
        current_app.logger.exception("close-out preview download failed (project %s, item %s, file %s)",
                                     project_id, item_id, file_id)
        return jsonify({"error": "Couldn't download the file from Procore."}), 502
    if upstream.status_code != 200:
        upstream.close()
        current_app.logger.warning("close-out preview: storage HTTP %s (project %s, item %s, file %s)",
                                   upstream.status_code, project_id, item_id, file_id)
        return jsonify({"error": f"Procore storage returned HTTP {upstream.status_code}."}), 502

    mime = preview_type(filename, upstream.headers.get("Content-Type"))
    if not mime:
        upstream.close()
        return jsonify({"error": "No preview for this file type.", "previewable": False}), 415

    def body():
        try:
            for chunk in upstream.iter_content(chunk_size=64 * 1024):
                if chunk:
                    yield chunk
        finally:
            upstream.close()

    headers = {
        "Content-Disposition": "inline; filename*=UTF-8''" + quote(filename),
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
    }
    if upstream.headers.get("Content-Length"):
        headers["Content-Length"] = upstream.headers["Content-Length"]
    return Response(stream_with_context(body()), status=200, mimetype=mime, headers=headers)


#LABEL A FILE (+ update Received in Procore). Body:
#   {project_id, item_id, file_id, doc_types: [labels], company_id?,
#    remove_received?: [labels], acknowledge_conflicts?: bool,
#    dry_run?: bool, confirm?: bool}
#
#doc_types        what's IN this file (our label). Docs here that aren't ticked
#                 in Procore get ticked.
#remove_received  EXPLICIT opt-in: docs to UNtick in Procore (the UI's "Also
#                 uncheck in Procore" box). Only these are ever removed —
#                 everything else ticked on the item stays. Must not overlap
#                 doc_types. Without it, un-tagging changes only our label.
#
#dry_run=true  -> NO writes anywhere. Re-reads the item and answers what a save
#                 would do: will_add / will_remove, what's already ticked, what
#                 can't be ticked, and remove_conflicts = other files on this
#                 item whose saved label still says they hold a doc being removed.
#confirm=true  -> if there are remove_conflicts and acknowledge_conflicts isn't
#                 true: 409, nothing written. Otherwise saves the label, then
#                 re-reads the item and applies exactly the adds and removes.
#                 A failed Procore write keeps the label; procore.ok = false.
#neither/both  -> 400. The page sends confirm only from its confirm step.


def _remove_conflicts(project_id, item_id, file_id, item, removing):
    #[{doc, files: [filename]}] — other files on this item labeled with a doc we're about to untick
    if not removing:
        return []
    others = [lbl for lbl in file_labels.get_project_labels(project_id).values()
              if lbl["item_id"] == str(item_id) and lbl["file_id"] != str(file_id)
              and find_file(item, lbl["file_id"]) is not None]       #still attached
    out = []
    for doc in removing:
        files = [lbl["filename"] or ("file " + lbl["file_id"]) for lbl in others if doc in (lbl["doc_types"] or [])]
        if files:
            out.append({"doc": doc, "files": files})
    return out


@closeout_bp.post("/closeout/label")
@cross_origin(origin=os.getenv("FRONTEND_URL"), supports_credentials=True)
def closeout_label():
    payload = request.get_json(silent=True) or {}
    company_id = str(payload.get("company_id") or config.DEFAULT_COMPANY_ID)
    project_id, item_id, file_id = payload.get("project_id"), payload.get("item_id"), payload.get("file_id")
    doc_types = payload.get("doc_types")
    remove = payload.get("remove_received", [])
    dry_run, confirm = payload.get("dry_run") is True, payload.get("confirm") is True
    acknowledged = payload.get("acknowledge_conflicts") is True

    try:
        project_id, item_id, file_id = int(project_id), int(item_id), int(file_id)
    except (TypeError, ValueError):
        return jsonify({"error": "project_id, item_id and file_id are required numbers"}), 400
    for name, value in (("doc_types", doc_types), ("remove_received", remove)):
        if not isinstance(value, list) or not all(isinstance(d, str) for d in value):
            return jsonify({"error": f"{name} must be a list of document type labels"}), 400
    if dry_run == confirm:
        return jsonify({"error": "Send dry_run: true to preview, or confirm: true to save."}), 400
    both = sorted(set(doc_types) & set(remove))
    if both:
        return jsonify({"error": f"Can't label a file as {', '.join(both)} and uncheck it in Procore at once."}), 400

    try:
        options = get_doc_type_labels(company_id)
        known = set(options.get("required") or []) | set(options.get("received") or [])
        unknown = [d for d in doc_types + remove if d not in known and d not in config.IGNORED_DOC_TYPES]
        if unknown:
            return jsonify({"error": f"Unknown document type(s): {', '.join(unknown)}"}), 400
        doc_types = [d for d in dict.fromkeys(doc_types) if d not in config.IGNORED_DOC_TYPES]
        remove = [d for d in dict.fromkeys(remove) if d not in config.IGNORED_DOC_TYPES]

        received_ids = get_received_option_ids(company_id)
        item = get_item(company_id, project_id, item_id)
        if item is None:
            return jsonify({"error": "That close-out item no longer exists in Procore."}), 404
        f = find_file(item, file_id)
        if f is None:
            return jsonify({"error": "That file isn't on this close-out item anymore."}), 404

        plan = plan_received_update(item, doc_types, received_ids, remove)
        conflicts = _remove_conflicts(project_id, item_id, file_id, item, plan["remove"])

        if dry_run:
            return jsonify({
                "dry_run": True,
                "will_add": plan["add"],
                "will_remove": plan["remove"],
                "already_received": plan["already"],
                "not_receivable": plan["not_receivable"],
                "remove_not_ticked": plan["not_ticked"],
                "remove_conflicts": conflicts,
                "current_label": file_labels.get_label(file_id),
            }), 200

        if conflicts and not acknowledged:
            return jsonify({"error": "Other files on this item are labeled with a document you're unchecking. "
                                     "Confirm again to uncheck it anyway.",
                            "remove_conflicts": conflicts}), 409

        #1. the label — saved no matter what happens in Procore
        label = file_labels.save_label(project_id, item_id, file_id, f.get("label"), doc_types,
                                       get_current_user_name(company_id))

        #2. update Received: re-read right before writing, add doc_types, remove ONLY `remove`
        procore = {"ok": True, "added": [], "removed": [], "already_received": [], "not_receivable": [],
                   "error": None}
        item_after = item
        try:
            done, item_after = update_received(company_id, project_id, item_id, doc_types, received_ids, remove)
            procore.update(added=done["add"], removed=done["remove"], already_received=done["already"],
                           not_receivable=done["not_receivable"])
        except PermissionError:
            raise
        except Exception as e:
            current_app.logger.exception("close-out label: Procore write failed (project %s, item %s, file %s)",
                                         project_id, item_id, file_id)
            procore.update(ok=False, error=str(e) if isinstance(e, CloseoutFetchError)
                           else "Procore update failed.")

        return jsonify({
            "label": label,
            "procore": procore,
            "row": row_for_item(item_after, options, project_id, company_id),
        }), 200

    except file_labels.LabelsUnavailable as e:
        #raised before the Procore write (the label is saved first), so nothing changed there
        current_app.logger.error("close-out label: %s (project %s, item %s, file %s)", e, project_id, item_id, file_id)
        return jsonify({"error": "Labels can't be saved right now (label storage is unavailable). "
                                 "Nothing was changed in Procore."}), 503
    except PermissionError as e:
        return jsonify({"error": str(e)}), 401
    except CloseoutFetchError as e:
        current_app.logger.warning("close-out label: %s (project %s, item %s, file %s)", e, project_id, item_id, file_id)
        return jsonify({"error": str(e)}), 502
    except Exception as e:
        current_app.logger.exception("close-out label failed (project %s, item %s, file %s)", project_id, item_id, file_id)
        return jsonify({"error": str(e)}), 500
