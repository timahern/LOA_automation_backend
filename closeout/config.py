#Every Procore ID the close-out tool depends on lives here and nowhere else.
#
#These come from DGC's company-level "Close Out Documentation" generic tool
#(company 71927). Verified against Joe & The Juice Wythe (project 3112630) in
#the spike — see scripts/closeout_spike.py and closeout/context.md.

DEFAULT_COMPANY_ID = "71927"

#the generic tool itself (GET /rest/v1.0/companies/71927/generic_tools)
TOOL_ID = 305682

#custom field definition IDs, as they appear on an item: custom_fields["custom_field_<id>"]
REQUIRED_FIELD_ID = 294896   #"Required Close Out Documents"         lov_entries (multi-select)
RECEIVED_FIELD_ID = 295620   #"Required Documents Received"          lov_entries (multi-select)
FILES_FIELD_ID    = 294897   #"Sub Contractor Closeout Attachments"  prostore_files

FIELD_REQUIRED = f"custom_field_{REQUIRED_FIELD_ID}"
FIELD_RECEIVED = f"custom_field_{RECEIVED_FIELD_ID}"
FIELD_FILES    = f"custom_field_{FILES_FIELD_ID}"

#"Open in Procore" link for one item. Verified 2026-11-24 against the browser URL
#of K-Tech's Close Out-8 (item 6796005, project 3112630). Needs company_id.
#Nothing else builds this link.
PROCORE_ITEM_URL = ("https://app.procore.com/webclients/host/companies/{company_id}/projects/{project_id}"
                    "/tools/generic-tool/details/{item_id}?tool_id={tool_id}&subtab=item")


def procore_item_url(company_id, project_id, item_id):
    return PROCORE_ITEM_URL.format(company_id=company_id, project_id=project_id,
                                   item_id=item_id, tool_id=TOOL_ID)


#Document types the tool pretends don't exist: dropped from the columns,
#per-doc statuses, required/received lists, flags, warnings and filename guesses.
#Attic Stock: can be marked required but the Received field has no option for
#it, so it could never be tracked — DGC doesn't chase it through this tool.
IGNORED_DOC_TYPES = [
    "Attic Stock",
]

#Fallback document types, used only if the LOV entry endpoint can't be read.
#Copied from GET /rest/v1.0/custom_field_definitions/<id>/custom_field_lov_entries
#on 2026-11-24, in that endpoint's position order. Labels found on items are
#added to these automatically, so a new option still shows up — it just won't
#appear as not_required until some item uses it.
FALLBACK_REQUIRED_LABELS = [
    "As Built Drawings",
    "Attic Stock",
    "Building Department Signoff",
    "Client Final Lien Waiver",
    "DGC Final Lien Waiver",
    "O&M Manuals",
    "Proof of OCIP Closeout",
    "Third Party Certificate of Compliance",
    "Warranty",
]
#the Received field has no "Attic Stock" option (true in Procore as of 2026-11-24)
FALLBACK_RECEIVED_LABELS = [l for l in FALLBACK_REQUIRED_LABELS if l != "Attic Stock"]


#Download package, "by doc type" layout: Procore doc type label ->
#  folder: the folder in the zip
#  file:   the doc-type words in each file name, "[Sub] [file]" -> "Mikoma DGC Lien Waiver.pdf"
#A label missing here (a new Procore option) falls back to the label itself for both.
PACKAGE_DOC_TYPES = {
    "DGC Final Lien Waiver":                 {"folder": "Lien Waivers - DGC",           "file": "DGC Lien Waiver"},
    "Client Final Lien Waiver":              {"folder": "Lien Waivers - Client",        "file": "Client Lien Waiver"},
    "Warranty":                              {"folder": "Warranties",                   "file": "Warranty"},
    "As Built Drawings":                     {"folder": "As-Builts",                    "file": "As-Built"},
    "Building Department Signoff":           {"folder": "Building Department Signoffs", "file": "Building Department Signoff"},
    "O&M Manuals":                           {"folder": "O&M Manuals",                  "file": "O&M Manual"},
    "Third Party Certificate of Compliance": {"folder": "Third Party Certificates",     "file": "Third Party Certificate"},
    "Proof of OCIP Closeout":                {"folder": "OCIP Closeout",                "file": "OCIP Closeout"},
}
