#Procore reads for the close-out tool. Read-only — nothing here writes to Procore.
#
#Auth is the house pattern via Sub-Chaser's procoreGet: the signed-in user's
#OAuth tokens (tokens=None -> flask session, or a WorkerTokens off-request),
#401 -> refresh -> retry, 429 backoff. Never the SSM/service tokens.

import logging

from sub_chaser.procore_fetch import procoreGet
from closeout import config

logger = logging.getLogger(__name__)

API = "https://api.procore.com/rest/v1.0"
PER_PAGE = 100


class CloseoutFetchError(Exception):
    #procore answered with something other than 200 for data the status needs
    pass


def get_closeout_items(company_id, project_id, tokens=None):

    #every item in the project's Close Out Documentation tool, all statuses.
    #the LIST endpoint is enough: the spike showed its rows carry custom_fields
    #and assignees identical to the per-item show endpoint, so this is one paged
    #call per project instead of one call per item.

    url = f"{API}/projects/{project_id}/generic_tools/{config.TOOL_ID}/generic_tool_items"
    items, page = [], 1
    while True:
        response = procoreGet(url, company_id, params={"page": page, "per_page": PER_PAGE}, tokens=tokens)
        if response.status_code != 200:
            raise CloseoutFetchError(
                f"Procore returned HTTP {response.status_code} listing Close Out Documentation items "
                f"for project {project_id}."
            )
        rows = response.json() or []
        items.extend(rows)
        total = response.headers.get("Total")
        if len(rows) < PER_PAGE or (total and total.isdigit() and len(items) >= int(total)):
            return items
        page += 1


def get_projects(company_id, tokens=None):

    #every project in the company, ACTIVE AND INACTIVE (close-out happens after
    #a job goes inactive). one paged call; the row already has project_number,
    #so no per-project lookups like getUserInfo.getProjects does.

    url = f"{API}/projects"
    projects, page = [], 1
    while True:
        response = procoreGet(url, company_id, params={"company_id": company_id, "filters[by_status]": "All",
                                                       "page": page, "per_page": 300}, tokens=tokens)
        if response.status_code != 200:
            raise CloseoutFetchError(f"Procore returned HTTP {response.status_code} listing projects.")
        rows = response.json() or []
        projects.extend({
            "id": p.get("id"),
            "name": p.get("name"),
            "number": p.get("project_number") or "",
            "active": bool(p.get("active")),
        } for p in rows)
        total = response.headers.get("Total")
        if len(rows) < 300 or (total and total.isdigit() and len(projects) >= int(total)):
            break
        page += 1
    #active first, then newest job number first ("25-069-G" > "24-025-G")
    return sorted(projects, key=lambda p: (not p["active"], _reverse_str(p["number"]), p["name"] or ""))


def get_project(company_id, project_id, tokens=None):
    #{id, name, number} for one project (the package's folder is named after the number)
    response = procoreGet(f"{API}/projects/{project_id}", company_id, params={"company_id": company_id},
                          tokens=tokens)
    if response.status_code != 200:
        raise CloseoutFetchError(f"Procore returned HTTP {response.status_code} reading project {project_id}.")
    body = response.json() or {}
    return {"id": body.get("id"), "name": body.get("name"), "number": body.get("project_number") or ""}


def _reverse_str(s):
    #sort key that puts larger strings first without reversing the whole tuple
    return tuple(-ord(c) for c in s)


def item_url(project_id, item_id):
    return f"{API}/projects/{project_id}/generic_tools/{config.TOOL_ID}/generic_tool_items/{item_id}"


def get_item(company_id, project_id, item_id, tokens=None):

    #one close-out item, fresh from Procore (None if it doesn't exist / 404)

    response = procoreGet(item_url(project_id, item_id), company_id, tokens=tokens)
    if response.status_code == 404:
        return None
    if response.status_code != 200:
        raise CloseoutFetchError(f"Procore returned HTTP {response.status_code} reading item {item_id}.")
    return response.json() or {}


def find_file(item, file_id):
    #the {id, label, url} entry for file_id in the item's attachments field, or None
    field = ((item or {}).get("custom_fields") or {}).get(config.FIELD_FILES) or {}
    for f in field.get("value") or []:
        if isinstance(f, dict) and str(f.get("id")) == str(file_id):
            return f
    return None


def get_file(company_id, project_id, item_id, file_id, tokens=None):

    #{id, label, url} for one file with a FRESH signed URL, or None if the item
    #doesn't hold that file. procore's links expire quickly, so this re-fetches
    #the item every time — the URL is used immediately and never stored,
    #logged or returned as JSON.

    item = get_item(company_id, project_id, item_id, tokens=tokens)
    return find_file(item, file_id) if item is not None else None


def get_file_url(company_id, project_id, item_id, file_id, tokens=None):
    f = get_file(company_id, project_id, item_id, file_id, tokens=tokens)
    return f.get("url") if f else None


def get_received_option_ids(company_id, tokens=None):

    #{label: lov entry id} for the Received field. writes must use THESE ids —
    #the Required field has its own ids for the same labels.

    response = procoreGet(
        f"{API}/custom_field_definitions/{config.RECEIVED_FIELD_ID}/custom_field_lov_entries",
        company_id, params={"company_id": company_id, "per_page": PER_PAGE}, tokens=tokens)
    if response.status_code != 200:
        raise CloseoutFetchError(f"HTTP {response.status_code} reading the Received field's options")
    return {e["label"]: e["id"] for e in response.json() or [] if e.get("label") and e.get("active", True)}


def get_current_user_name(company_id, tokens=None):
    #who is labeling: the signed-in Procore user's name (not their login/email)
    try:
        response = procoreGet(f"{API}/me", company_id, tokens=tokens)
        if response.status_code == 200:
            body = response.json() or {}
            return body.get("name") or f"Procore user {body.get('id')}"
    except PermissionError:
        raise
    except Exception:
        logger.exception("close-out: couldn't read the current Procore user")
    return None


def _get_lov_labels(company_id, field_definition_id, tokens=None):

    #active option labels for one multi-select custom field, in procore's order.
    #note: the company-scoped path (/companies/{id}/custom_field_definitions/...)
    #is a 404 — this unscoped path with ?company_id= is the one that works.

    response = procoreGet(
        f"{API}/custom_field_definitions/{field_definition_id}/custom_field_lov_entries",
        company_id,
        params={"company_id": company_id, "per_page": PER_PAGE},
        tokens=tokens,
    )
    if response.status_code != 200:
        raise CloseoutFetchError(f"HTTP {response.status_code} reading options for field {field_definition_id}")
    entries = sorted(response.json() or [], key=lambda e: e.get("position") or 0)
    return [e["label"] for e in entries if e.get("active", True) and e.get("label")]


def get_doc_type_labels(company_id, tokens=None):

    #the document types the tool offers, per field:
    #   {"required": [...], "received": [...], "source": "procore" | "fallback"}
    #falls back to the labels in config if procore won't give us the options.

    try:
        return {
            "required": _get_lov_labels(company_id, config.REQUIRED_FIELD_ID, tokens),
            "received": _get_lov_labels(company_id, config.RECEIVED_FIELD_ID, tokens),
            "source": "procore",
        }
    except PermissionError:
        raise
    except Exception:
        logger.exception("close-out: couldn't read document type options from Procore; using config fallback")
        return {
            "required": list(config.FALLBACK_REQUIRED_LABELS),
            "received": list(config.FALLBACK_RECEIVED_LABELS),
            "source": "fallback",
        }
