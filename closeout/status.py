#Close-out status for a project: one row per Close Out Documentation item.
#
#build_row() / build_status() are pure (no Procore calls) so they can be tested
#against saved JSON. get_closeout_status() is the only function that fetches.
#
#Documents are matched by LABEL, never by option id: the same choice has a
#different id in each field (Warranty is 255374 under Required, 256225 under
#Received). Order inside the fields is ignored.

import json
import logging
import os

from closeout import config
from closeout import labels as file_labels
from closeout.doc_types import guess_doc_type
from closeout.procore_fetch import get_closeout_items, get_doc_type_labels

MOCK_FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "3112630_items.json")

#per-document statuses
NOT_REQUIRED = "not_required"
MISSING = "missing"
#required, not ticked Received, but an attached file's NAME looks like it.
#a filename guess, not proof — the APM still has to confirm and tick it.
LIKELY_RECEIVED = "likely_received"
RECEIVED = "received"
RECEIVED_NOT_REQUIRED = "received_not_required"
UNKNOWN = "unknown"

_IGNORED = frozenset(config.IGNORED_DOC_TYPES)


def _without_ignored(labels):
    return [l for l in (labels or []) if l not in _IGNORED]


def _labels(item, field):

    #the labels selected in a multi-select field, or None if the field isn't on
    #the item at all (older items use a field set with no Received field).
    #IGNORED_DOC_TYPES are dropped here, so they never reach a row.

    custom_fields = item.get("custom_fields") or {}
    if field not in custom_fields:
        return None
    value = (custom_fields.get(field) or {}).get("value") or []
    seen, out = set(_IGNORED), []
    for entry in value:
        label = (entry or {}).get("label")
        if label and label not in seen:
            seen.add(label)
            out.append(label)
    return out


def _files(item, doc_type_labels, labels=None):

    #id + label + what the file is. no URLs: they're signed links that only
    #work briefly, so callers must never store or show them.
    #
    #what the file is: a SAVED LABEL (closeout/labels.py — a human opened it)
    #wins over the filename guess. doc_types is the effective list either way;
    #a label can name several types (combined PDF) or none ([] = "none of these").

    labels = labels or {}
    value = ((item.get("custom_fields") or {}).get(config.FIELD_FILES) or {}).get("value") or []
    out = []
    for f in value:
        if not isinstance(f, dict):
            continue
        saved = labels.get(str(f.get("id")))
        if saved is not None:
            types = [d for d in saved.get("doc_types") or [] if d not in _IGNORED]
            out.append({
                "id": f.get("id"),
                "label": f.get("label"),
                "guessed_type": types[0] if len(types) == 1 else None,
                "doc_types": types,
                "labeled": True,
                "labeled_by": saved.get("labeled_by"),
                "labeled_at": saved.get("labeled_at"),
            })
        else:
            #a guess only — a combined PDF can hold several documents (see doc_types.py)
            guess = guess_doc_type(f.get("label"), doc_type_labels)
            out.append({
                "id": f.get("id"),
                "label": f.get("label"),
                "guessed_type": guess,
                "doc_types": [guess] if guess else [],
                "labeled": False,
            })
    return out


def _assignees(item):
    #names and companies only — no logins/emails in the API response
    return [{
        "id": a.get("id"),
        "name": a.get("name"),
        "company": (a.get("company") or {}).get("name"),
    } for a in (item.get("assignees") or [])]


def doc_type_universe(doc_types, items):

    #every document type to report on, in a stable order: the Required field's
    #options, then Received-only options, then any label seen on an item that
    #neither option list knows about (a renamed/retired option, or the
    #fallback list being out of date)

    universe = []
    for label in list(doc_types.get("required") or []) + list(doc_types.get("received") or []):
        if label not in universe:
            universe.append(label)
    for item in items:
        for field in (config.FIELD_REQUIRED, config.FIELD_RECEIVED):
            for label in _labels(item, field) or []:
                if label not in universe:
                    universe.append(label)
    return universe


def build_row(item, universe, receivable, labels=None):

    #one item -> one row. `universe` is every document type to report on;
    #`receivable` is the set of labels the Received field can actually hold.

    required = _labels(item, config.FIELD_REQUIRED) or []
    received = _labels(item, config.FIELD_RECEIVED)      #None = field not on this item
    files = _files(item, universe, labels)

    req, rec = set(required), set(received or [])
    #doc types some attached file covers: its saved label, else its filename
    #guess. a file with neither (e.g. an unlabeled combined Report_016555.pdf)
    #contributes nothing here — it lands in unclassified_files instead.
    guessed = {d for f in files for d in f["doc_types"]}
    docs = {}
    for label in universe:
        if label in req:
            if received is None or label not in receivable:
                #can't tell: no Received field on this item, or the Received
                #field has no option for this document
                docs[label] = UNKNOWN
            elif label in rec:
                docs[label] = RECEIVED
            elif label in guessed:
                docs[label] = LIKELY_RECEIVED
            else:
                docs[label] = MISSING
        elif label in rec:
            docs[label] = RECEIVED_NOT_REQUIRED
        else:
            docs[label] = NOT_REQUIRED

    status_type = (item.get("status_type") or item.get("status") or "").strip().lower()
    is_closed = status_type == "closed"

    statuses = set(docs.values())

    #rough sanity checks, deliberately file-COUNT based: one combined PDF can
    #stand in for several documents, so we never compare files to documents 1:1
    flags = {
        #only TRUE gaps: required, not ticked, and no file that looks like it
        "closed_incomplete": is_closed and MISSING in statuses,
        #the only gaps are docs that a file seems to cover — someone needs to
        #open the file and tick Received, but nothing is known to be missing
        "unconfirmed": LIKELY_RECEIVED in statuses and not statuses & {MISSING, UNKNOWN},
        "received_unknown": UNKNOWN in statuses,
        "files_without_received": bool(files) and not received,
        "received_without_files": bool(received) and not files,
    }

    return {
        "id": item.get("id"),
        "number": item.get("position"),
        "subject": (item.get("title") or "").strip(),
        "status": "closed" if is_closed else "open",
        "status_raw": item.get("status"),
        "assignees": _assignees(item),
        #updated_at, so ANY edit counts — an APM tweaking the item bumps it too.
        #named last_updated (not last_activity) so nobody reads it as "sub activity".
        "last_updated": item.get("updated_at"),
        "required": required,
        "received": received,
        "files": files,
        #files nobody has labeled whose name points at no single doc type (no
        #match, or several — often a combined PDF). a labeled file never lands
        #here, even when its label is "none of these".
        "unclassified_files": [{"id": f["id"], "label": f["label"]} for f in files
                               if not f["labeled"] and not f["guessed_type"]],
        "docs": docs,
        "flags": flags,
    }


def build_status(items, doc_types, labels=None):

    #all rows + a summary. pure: give it items, option lists and (optionally)
    #saved file labels {file_id(str): label}, get the payload.

    #ignored types leave here (option lists) and in _labels (item fields), so
    #they're absent from columns, statuses, flags, warnings and filename guesses
    doc_types = dict(doc_types,
                     required=_without_ignored(doc_types.get("required")),
                     received=_without_ignored(doc_types.get("received")))

    universe = doc_type_universe(doc_types, items)
    receivable = set(doc_types.get("received") or [])
    #labels seen on items count as receivable too (fallback list may be stale)
    for item in items:
        receivable.update(_labels(item, config.FIELD_RECEIVED) or [])

    rows = sorted((build_row(i, universe, receivable, labels) for i in items),
                  key=lambda r: _position_key(r["number"]))

    warnings = []
    not_receivable = [l for l in (doc_types.get("required") or []) if l not in receivable]
    if not_receivable:
        warnings.append(
            "These documents can be marked required but have no option in "
            f"'Required Documents Received', so they always show as unknown: {', '.join(not_receivable)}"
        )
    if doc_types.get("source") == "fallback":
        warnings.append("Document types came from the built-in list, not Procore; a new option may be missing.")

    return {
        "tool_id": config.TOOL_ID,
        "doc_types": universe,
        "doc_types_source": doc_types.get("source"),
        "rows": rows,
        #what the Received field can hold — the label UI only offers to mark these
        "receivable": [d for d in universe if d in receivable],
        "summary": {
            "items": len(rows),
            "open": sum(r["status"] == "open" for r in rows),
            "closed": sum(r["status"] == "closed" for r in rows),
            "flagged": {flag: [r["number"] for r in rows if r["flags"][flag]]
                        for flag in ("closed_incomplete", "unconfirmed", "received_unknown",
                                     "files_without_received", "received_without_files")},
        },
        "warnings": warnings,
    }


def _position_key(number):
    #"Close Out-7" sorts before "Close Out-10"
    digits = "".join(ch for ch in str(number or "") if ch.isdigit())
    return (int(digits) if digits else 10**9, str(number or ""))


LABELS_UNAVAILABLE_WARNING = ("Saved file labels couldn't be loaded, so files are matched by filename only "
                              "and labels can't be saved right now.")


def _project_labels(project_id):
    #(labels, warning) — a broken label DB must not take the whole tracker down
    try:
        return file_labels.get_project_labels(project_id), None
    except file_labels.LabelsUnavailable as e:
        logging.getLogger(__name__).warning("close-out: %s (project %s)", e, project_id)
        return {}, LABELS_UNAVAILABLE_WARNING


def _with_labels(items, doc_types, project_id, company_id):
    labels, warning = _project_labels(project_id)
    result = _finish(build_status(items, doc_types, labels), project_id, company_id)
    result["labels_available"] = warning is None
    if warning:
        result["warnings"].append(warning)
    return result


def get_closeout_status(project_id, company_id=None, tokens=None):

    #the service entry point: fetch the project's items + the option lists, build rows

    company_id = str(company_id or config.DEFAULT_COMPANY_ID)
    items = get_closeout_items(company_id, project_id, tokens=tokens)
    doc_types = get_doc_type_labels(company_id, tokens=tokens)
    return _with_labels(items, doc_types, project_id, company_id)


def get_mock_status():

    #the sanitized Joe & The Juice Wythe fixture, run through the real
    #build_status — for styling the page without Procore. no network calls.

    with open(MOCK_FIXTURE, encoding="utf-8") as fh:
        fx = json.load(fh)
    project_id = fx.get("project_id", "3112630")
    result = _with_labels(fx["items"], fx["doc_types"], project_id, config.DEFAULT_COMPANY_ID)
    result["mock"] = True
    return result


def row_for_item(item, doc_types, project_id, company_id):

    #one item -> its row, exactly as get_closeout_status would build it (for
    #handing back an updated row after a label save without a full reload)

    return _with_labels([item], doc_types, project_id, company_id)["rows"][0]


def _finish(result, project_id, company_id):
    result["project_id"] = str(project_id)
    result["company_id"] = str(company_id)
    #a plain web link to the item (not a file URL — nothing signed or expiring)
    for row in result["rows"]:
        row["procore_url"] = config.procore_item_url(company_id, project_id, row["id"])
    return result
