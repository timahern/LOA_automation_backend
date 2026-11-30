#First-pass guess at which close-out document a file is, from its filename.
#
#ONE FILE IS NOT ONE DOCUMENT. Subs often send a single combined PDF (e.g.
#"Report_016555.pdf" covered both the lien waiver and the warranty on three
#Joe & The Juice items). So:
#   - a filename that matches no rule -> None (we don't know what's inside)
#   - a filename that matches SEVERAL types -> None too, for now; we don't
#     pick one and pretend the rest aren't there
#   - nothing else in the tool may treat a guess as proof a document arrived
#
#Room for later: matching_doc_types() already returns every type a filename
#points at. When a file can cover several types, expose that list instead of
#collapsing it to one in guess_doc_type(). Not built yet on purpose.

import re

from closeout import config

#(document type label, patterns). Labels must match the tool's LOV entries
#exactly; a rule whose label isn't among the project's options never fires.
#Patterns run against a normalized filename: lowercase, separators -> spaces.
RULES = [
    #no word boundaries on purpose: catches run-together names (SubWarrantyForm)
    #and misspellings (waranty, warrenty, warrantee, warranties). "warrant" alone
    #doesn't match. A letter of guarantee is the same document.
    ("Warranty", [r"war{1,2}[ae]nt(y|ies|ees?)", r"\bguarant(ee|ees|y|ies)\b"]),
    ("As Built Drawings", [r"\bas ?buil[dt]s?\b",                    #as built, as-built, asbuilt, "as build"
                           r"(^| )ab ?\d+( |$)"]),                    #AB-1 / AB 1 / AB1 — only as a whole token
    ("O&M Manuals", [r"\bo ?& ?m\b", r"\bo and m\b",
                     r"\boperations? (and |& )?maintenance\b",   #"operation/maintenance" normalizes to "operation maintenance"
                     #bare / install / operation / maintenance manual — but NOT
                     #"Manual J / D / S", the ACCA HVAC load / duct / equipment calcs
                     r"\bmanuals?\b(?! [jds]\b)"]),
    ("Attic Stock", [r"\battic stock\b", r"\bextra (stock|material)\b"]),
    ("Building Department Signoff", [r"\bpermits?\b", r"\bsign ?offs?\b", r"\bdob\b"]),
    ("Third Party Certificate of Compliance", [r"\bthird party\b", r"\b3rd party\b",
                                               r"\bcertificates? of compliance\b", r"\bcocs?\b"]),
    ("Proof of OCIP Closeout", [r"\bocip\b"]),
    #lien waivers: "Client ..." when the name says client, otherwise DGC's
    ("Client Final Lien Waiver", [r"\bclient\b.*\b(flw|final lien|lien waiver|release of lien)\b",
                                  r"\b(flw|final lien|lien waiver|release of lien)\b.*\bclient\b"]),
    ("DGC Final Lien Waiver", [r"\bflw\b", r"\bfinal lien\b", r"\blien waiver\b", r"\brelease of lien\b"]),
]


def _normalize(filename):
    name = (filename or "").lower()
    name = re.sub(r"\.[a-z0-9]{1,5}$", "", name)       #drop the extension
    name = re.sub(r"[_\-.()\[\]/\\,+]+", " ", name)     #separators (incl. / \ , +) -> spaces
    return " ".join(name.split())


def matching_doc_types(filename, labels):

    #every document type in `labels` that the filename points at, in RULES order

    name = _normalize(filename)
    allowed = set(labels or []) - set(config.IGNORED_DOC_TYPES)
    found = [label for label, patterns in RULES
             if label in allowed and any(re.search(p, name) for p in patterns)]

    #a client lien waiver is also matched by the generic DGC rule — keep the specific one
    if "Client Final Lien Waiver" in found and "DGC Final Lien Waiver" in found:
        found.remove("DGC Final Lien Waiver")
    return found


def guess_doc_type(filename, labels):

    #one document type label, or None if nothing matches or the name points at
    #more than one type (likely a combined PDF — see the note at the top)

    found = matching_doc_types(filename, labels)
    return found[0] if len(found) == 1 else None
