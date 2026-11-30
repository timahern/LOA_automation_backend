#The ONE thing the close-out tool writes to Procore: ticking options in an
#item's "Required Documents Received" field (custom_field_295620).
#
#Rules (proven on Sandbox 878603, see context.md):
#   - PATCH {"generic_tool_item": {"custom_field_295620": [lov ids]}} REPLACES
#     the whole list. So we re-read the item immediately before every write and
#     send what's there NOW, plus the new options, minus ONLY the options the
#     caller explicitly listed in `remove` — never a list we cached.
#   - Adding is the default. Removing is a separate, explicit opt-in
#     (remove_received on POST /closeout/label, the "Also uncheck in Procore"
#     box in the UI). Un-tagging a file WITHOUT that opt-in changes only our
#     label DB (labels.py). Nothing not named in `remove` is ever dropped.
#   - Ids are the RECEIVED field's own LOV ids, mapped by label.
#   - Closed items accept the write and stay closed. updated_at moves to now.
#   - Called only from POST /closeout/label with confirm=true, which the page
#     sends only after the user has seen exactly what will be checked and
#     unchecked.
#
#Auth: the signed-in user's own session tokens (same as procoreGet).

import logging
import time

import requests

from closeout import config
from closeout.procore_fetch import CloseoutFetchError, get_item, item_url
from sub_chaser.procore_fetch import getAccessToken, refreshAccessToken, _rateLimitWait

logger = logging.getLogger(__name__)


def procorePatch(url, company_id, body, tokens=None):

    #one PATCH with the house 401 -> refresh -> retry and short 429 backoff

    def send(access_token):
        return requests.patch(url, json=body, timeout=60, headers={
            "Authorization": f"Bearer {access_token}",
            "Procore-Company-Id": str(company_id),
            "Accept": "application/json",
            "Content-Type": "application/json",
        })

    response = send(getAccessToken(tokens))
    if response.status_code == 401:
        response = send(refreshAccessToken(tokens))
    retries = 0
    while response.status_code == 429 and retries < 3:
        time.sleep(_rateLimitWait(response, retries))
        retries += 1
        response = send(getAccessToken(tokens))
    return response


def received_entries(item):
    #[(lov id, label)] currently ticked in the item's Received field
    value = ((item.get("custom_fields") or {}).get(config.FIELD_RECEIVED) or {}).get("value") or []
    return [(e.get("id"), e.get("label")) for e in value if isinstance(e, dict)]


def plan_received_update(item, doc_labels, received_option_ids, remove=None):

    #pure: what ticking `doc_labels` and unticking `remove` would change.
    #   add            labels that will be newly ticked
    #   already        labels already ticked (left alone)
    #   not_receivable labels the Received field has no option for (can't tick)
    #   remove         labels that will be UNticked (asked for AND ticked now)
    #   not_ticked     labels asked to remove that aren't ticked (nothing to do)
    #   ids            the full id list to send: current - remove + add
    #a label can't be both added and removed — the caller rejects that first.

    remove = [l for l in dict.fromkeys(remove or [])]
    current = received_entries(item)
    current_labels = {l for _, l in current}
    add, already, not_receivable = [], [], []
    for label in doc_labels or []:
        if label in config.IGNORED_DOC_TYPES or label in remove:
            continue
        if label in current_labels:
            already.append(label)
        elif label not in received_option_ids:
            not_receivable.append(label)
        elif label not in add:
            add.append(label)
    removing = [l for l in remove if l in current_labels]
    not_ticked = [l for l in remove if l not in current_labels]
    kept_ids = [i for i, l in current if l not in removing]
    ids = kept_ids + [received_option_ids[l] for l in add if received_option_ids[l] not in kept_ids]
    return {"add": add, "already": already, "not_receivable": not_receivable,
            "remove": removing, "not_ticked": not_ticked, "ids": ids}


def update_received(company_id, project_id, item_id, doc_labels, received_option_ids, remove=None, tokens=None):

    #re-read the item, merge, write. returns (plan, item_after).
    #item_after is the item as Procore returned it after the PATCH (or the
    #fresh read, if there was nothing to change).

    item = get_item(company_id, project_id, item_id, tokens=tokens)    #re-read RIGHT before writing
    if item is None:
        raise CloseoutFetchError(f"Item {item_id} no longer exists in Procore.")
    plan = plan_received_update(item, doc_labels, received_option_ids, remove)
    if not plan["add"] and not plan["remove"]:
        return plan, item

    #belt and braces: everything ticked now that we weren't told to remove
    #must still be in what we send
    keep = {i for i, l in received_entries(item) if l not in plan["remove"]}
    assert keep <= set(plan["ids"]), "would drop a Received option that wasn't asked for"

    response = procorePatch(item_url(project_id, item_id), company_id,
                            {"generic_tool_item": {config.FIELD_RECEIVED: plan["ids"]}}, tokens=tokens)
    if response.status_code != 200:
        raise CloseoutFetchError(f"Procore returned HTTP {response.status_code} updating item {item_id}.")
    after = response.json() or {}
    ticked = {l for _, l in received_entries(after)}
    problems = [f"didn't check {l}" for l in plan["add"] if l not in ticked] +                [f"didn't uncheck {l}" for l in plan["remove"] if l in ticked]
    if problems:
        raise CloseoutFetchError(f"Procore accepted the update but {'; '.join(problems)}.")
    logger.info("close-out: Received on project %s item %s: +%s -%s", project_id, item_id, plan["add"], plan["remove"])
    return plan, after


def add_received(company_id, project_id, item_id, doc_labels, received_option_ids, tokens=None):
    #add-only (no removals) — kept for callers that never uncheck
    return update_received(company_id, project_id, item_id, doc_labels, received_option_ids, tokens=tokens)
