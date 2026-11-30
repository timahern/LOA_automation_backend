#Offline tests for the close-out tool — no Procore calls, no .env needed.
#
#   python -m unittest closeout.test_closeout -v
#
#Most tests run against closeout/fixtures/3112630_items.json: the real Close
#Out Documentation items from Joe&The Juice-Buildout-Wythe (25-020-G), sanitized
#(no URLs, sig params, emails or descriptions), plus the real LOV option lists.

import copy
import json
import os
import unittest
from unittest import mock

from flask import Flask

from closeout import config
from closeout import status as st
from closeout.doc_types import guess_doc_type, matching_doc_types
from closeout.procore_fetch import CloseoutFetchError
from closeout import procore_write as pw

import tempfile
from closeout import labels as file_labels

#every test uses a throwaway label DB — never closeout/labels.db
_TMP = tempfile.mkdtemp(prefix="closeout_test_")
file_labels.DB_PATH = os.path.join(_TMP, "labels.db")

FIXTURE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "3112630_items.json")


def load_fixture():
    with open(FIXTURE, encoding="utf-8") as f:
        return json.load(f)


def row_by_number(result, number):
    return next(r for r in result["rows"] if r["number"] == number)


class RealProjectStatus(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.fx = load_fixture()
        cls.result = st.build_status(cls.fx["items"], cls.fx["doc_types"])

    def test_one_row_per_item_in_order(self):
        self.assertEqual([r["number"] for r in self.result["rows"]],
                         [f"Close Out-{n}" for n in range(1, 10)])

    def test_doc_types_come_from_procore_lov_entries(self):
        self.assertEqual(self.result["doc_types_source"], "procore")
        self.assertEqual(len(self.fx["doc_types"]["required"]), 9)          #procore offers 9...
        self.assertEqual(len(self.result["doc_types"]), 8)                  #...Attic Stock is ignored
        self.assertNotIn("Attic Stock", self.result["doc_types"])

    def test_mikoma_everything_received(self):
        r = row_by_number(self.result, "Close Out-7")
        self.assertEqual(r["subject"], "Mikoma - Electric")
        self.assertEqual(r["status"], "closed")
        received = [d for d, s in r["docs"].items() if s == st.RECEIVED]
        self.assertCountEqual(received, ["DGC Final Lien Waiver", "As Built Drawings",
                                         "Warranty", "Building Department Signoff"])
        self.assertNotIn(st.MISSING, r["docs"].values())
        self.assertFalse(r["flags"]["closed_incomplete"])
        self.assertEqual(r["docs"]["O&M Manuals"], st.NOT_REQUIRED)

    def test_ktech_sprinkler_closed_with_missing_docs(self):
        r = row_by_number(self.result, "Close Out-8")
        missing = [d for d, s in r["docs"].items() if s == st.MISSING]
        self.assertCountEqual(missing, ["As Built Drawings", "Building Department Signoff"])
        self.assertTrue(r["flags"]["closed_incomplete"])

    def test_ceramic_tile_extra_and_missing(self):
        r = row_by_number(self.result, "Close Out-3")
        self.assertEqual(r["docs"]["Warranty"], st.MISSING)
        self.assertEqual(r["docs"]["Client Final Lien Waiver"], st.RECEIVED_NOT_REQUIRED)
        self.assertTrue(r["flags"]["closed_incomplete"])

    def test_summary_flags(self):
        self.assertEqual(self.result["summary"]["flagged"]["closed_incomplete"], ["Close Out-3", "Close Out-8"])
        self.assertEqual(self.result["summary"]["closed"], 9)

    def test_no_warnings_once_attic_stock_is_ignored(self):
        #the only warning on this project was "Attic Stock can't be received"
        self.assertEqual(self.result["warnings"], [])

    def test_last_updated_is_updated_at(self):
        r = row_by_number(self.result, "Close Out-7")
        item = next(i for i in self.fx["items"] if i["position"] == "Close Out-7")
        self.assertEqual(r["last_updated"], item["updated_at"])
        self.assertNotIn("last_activity", r)

    def test_assignees_have_no_logins(self):
        r = row_by_number(self.result, "Close Out-7")
        self.assertTrue(r["assignees"])
        for a in r["assignees"]:
            self.assertEqual(set(a), {"id", "name", "company"})

    def test_files_are_id_label_guess_only(self):
        for r in self.result["rows"]:
            for f in r["files"]:
                self.assertEqual(set(f), {"id", "label", "guessed_type", "doc_types", "labeled"})
        self.assertNotIn("http", json.dumps(self.result))

    def test_one_combined_file_counts_as_files_present(self):
        #Close Out-1..3: a single Report_016555.pdf stands in for two documents
        for n in (1, 2, 3):
            r = row_by_number(self.result, f"Close Out-{n}")
            self.assertEqual(len(r["files"]), 1)
            self.assertIsNone(r["files"][0]["guessed_type"])
            self.assertFalse(r["flags"]["files_without_received"])
            self.assertFalse(r["flags"]["received_without_files"])


class DocStatusRules(unittest.TestCase):

    def setUp(self):
        self.fx = load_fixture()
        self.mikoma = copy.deepcopy(next(i for i in self.fx["items"] if i["position"] == "Close Out-7"))

    def build(self, item, doc_types=None):
        return st.build_status([item], doc_types or self.fx["doc_types"])["rows"][0]

    def test_old_field_set_without_received_field(self):
        del self.mikoma["custom_fields"][config.FIELD_RECEIVED]
        r = self.build(self.mikoma)
        self.assertIsNone(r["received"])
        for label in r["required"]:
            self.assertEqual(r["docs"][label], st.UNKNOWN)
        self.assertEqual(r["docs"]["O&M Manuals"], st.NOT_REQUIRED)
        self.assertTrue(r["flags"]["received_unknown"])
        self.assertFalse(r["flags"]["closed_incomplete"])     #unknown is not missing
        self.assertTrue(r["flags"]["files_without_received"])

    def test_matches_by_label_not_option_id(self):
        req = self.mikoma["custom_fields"][config.FIELD_REQUIRED]["value"]
        rec = self.mikoma["custom_fields"][config.FIELD_RECEIVED]["value"]
        warranty_ids = {e["id"] for e in req + rec if e["label"] == "Warranty"}
        self.assertEqual(len(warranty_ids), 2)                #different ids per field...
        self.assertEqual(self.build(self.mikoma)["docs"]["Warranty"], st.RECEIVED)  #...still matched

    def test_order_does_not_matter(self):
        self.mikoma["custom_fields"][config.FIELD_RECEIVED]["value"].reverse()
        self.assertNotIn(st.MISSING, self.build(self.mikoma)["docs"].values())

    def test_ignored_doc_type_is_skipped_everywhere(self):
        self.assertIn("Attic Stock", config.IGNORED_DOC_TYPES)
        cf = self.mikoma["custom_fields"]
        cf[config.FIELD_REQUIRED]["value"].append({"id": 664444, "label": "Attic Stock"})
        cf[config.FIELD_RECEIVED]["value"].append({"id": 999999, "label": "Attic Stock"})
        cf[config.FIELD_FILES]["value"].append({"id": 1, "label": "Attic Stock delivery.pdf"})
        result = st.build_status([self.mikoma], self.fx["doc_types"])
        r = result["rows"][0]
        self.assertNotIn("Attic Stock", result["doc_types"])                 #no column
        self.assertNotIn("Attic Stock", r["docs"])                           #no per-doc status
        self.assertNotIn("Attic Stock", r["required"])
        self.assertNotIn("Attic Stock", r["received"])
        self.assertFalse(r["flags"]["received_unknown"])                     #doesn't trip flags
        self.assertFalse(r["flags"]["closed_incomplete"])
        self.assertEqual(result["warnings"], [])                             #no warning
        self.assertIsNone(r["files"][-1]["guessed_type"])                    #no filename guess
        self.assertIsNone(guess_doc_type("attic-stock receipt.pdf", ["Attic Stock", "Warranty"]))

    def test_ignored_doc_type_alone_does_not_flag_closed_item(self):
        #an item that ONLY requires Attic Stock has nothing left to track
        cf = self.mikoma["custom_fields"]
        cf[config.FIELD_REQUIRED]["value"] = [{"id": 664444, "label": "Attic Stock"}]
        cf[config.FIELD_RECEIVED]["value"] = []
        r = self.build(self.mikoma)
        self.assertEqual(r["required"], [])
        self.assertNotIn(st.MISSING, r["docs"].values())
        self.assertNotIn(st.UNKNOWN, r["docs"].values())
        self.assertFalse(r["flags"]["closed_incomplete"])

    def test_open_item_missing_is_not_closed_incomplete(self):
        self.mikoma["status"] = self.mikoma["status_type"] = "Open"
        self.mikoma["custom_fields"][config.FIELD_RECEIVED]["value"] = []
        self.mikoma["custom_fields"][config.FIELD_FILES]["value"] = []   #no files -> truly missing
        r = self.build(self.mikoma)
        self.assertEqual(r["status"], "open")
        self.assertIn(st.MISSING, r["docs"].values())
        self.assertFalse(r["flags"]["closed_incomplete"])

    #--- likely_received ---------------------------------------------------

    def test_files_cover_everything_but_nothing_ticked(self):
        #Mikoma's 5 files guess as Warranty, As Built x2, Signoff, DGC FLW
        self.mikoma["custom_fields"][config.FIELD_RECEIVED]["value"] = []
        r = self.build(self.mikoma)
        for doc in r["required"]:
            self.assertEqual(r["docs"][doc], st.LIKELY_RECEIVED, doc)
        self.assertFalse(r["flags"]["closed_incomplete"])     #nothing truly missing
        self.assertTrue(r["flags"]["unconfirmed"])            #only gaps are likely_received
        self.assertTrue(r["flags"]["files_without_received"])

    def test_one_doc_without_a_matching_file_is_missing(self):
        cf = self.mikoma["custom_fields"]
        cf[config.FIELD_RECEIVED]["value"] = []
        cf[config.FIELD_FILES]["value"] = [f for f in cf[config.FIELD_FILES]["value"]
                                          if "permit" not in f["label"].lower()]
        r = self.build(self.mikoma)
        self.assertEqual(r["docs"]["Building Department Signoff"], st.MISSING)
        self.assertEqual(r["docs"]["Warranty"], st.LIKELY_RECEIVED)
        self.assertTrue(r["flags"]["closed_incomplete"])
        self.assertFalse(r["flags"]["unconfirmed"])           #has a true gap, so not "only unconfirmed"

    def test_ticked_received_wins_over_file_guess(self):
        r = self.build(self.mikoma)
        self.assertEqual(r["docs"]["Warranty"], st.RECEIVED)
        self.assertNotIn(st.LIKELY_RECEIVED, r["docs"].values())
        self.assertFalse(r["flags"]["unconfirmed"])

    def test_file_for_a_doc_that_is_not_required_changes_nothing(self):
        self.mikoma["custom_fields"][config.FIELD_FILES]["value"].append({"id": 9, "label": "O&M Manual.pdf"})
        r = self.build(self.mikoma)
        self.assertEqual(r["docs"]["O&M Manuals"], st.NOT_REQUIRED)

    def test_unknown_gap_blocks_unconfirmed(self):
        cf = self.mikoma["custom_fields"]
        cf[config.FIELD_RECEIVED]["value"] = []
        cf[config.FIELD_REQUIRED]["value"].append({"id": 2, "label": "Brand New Doc"})   #can't be received
        r = self.build(self.mikoma)
        self.assertEqual(r["docs"]["Brand New Doc"], st.UNKNOWN)
        self.assertIn(st.LIKELY_RECEIVED, r["docs"].values())
        self.assertFalse(r["flags"]["unconfirmed"])
        self.assertTrue(r["flags"]["received_unknown"])

    def test_combined_pdf_is_unclassified_and_proves_nothing(self):
        r = row_by_number(st.build_status(self.fx["items"], self.fx["doc_types"]), "Close Out-3")
        self.assertEqual(r["unclassified_files"], [{"id": r["files"][0]["id"], "label": "Report_016555.pdf"}])
        self.assertEqual(r["docs"]["Warranty"], st.MISSING)   #Report_016555.pdf doesn't count as a warranty
        self.assertTrue(r["flags"]["closed_incomplete"])

    def test_unclassified_files_empty_when_all_guessed(self):
        self.assertEqual(self.build(self.mikoma)["unclassified_files"], [])

    def test_summary_lists_unconfirmed(self):
        self.mikoma["custom_fields"][config.FIELD_RECEIVED]["value"] = []
        result = st.build_status([self.mikoma], self.fx["doc_types"])
        self.assertEqual(result["summary"]["flagged"]["unconfirmed"], ["Close Out-7"])
        self.assertEqual(result["summary"]["flagged"]["closed_incomplete"], [])

    def test_received_without_files(self):
        self.mikoma["custom_fields"][config.FIELD_FILES]["value"] = []
        self.assertTrue(self.build(self.mikoma)["flags"]["received_without_files"])

    def test_fallback_doc_types_and_unknown_labels_are_added(self):
        self.mikoma["custom_fields"][config.FIELD_REQUIRED]["value"].append({"id": 1, "label": "Brand New Doc"})
        fallback = {"required": list(config.FALLBACK_REQUIRED_LABELS),
                    "received": list(config.FALLBACK_RECEIVED_LABELS), "source": "fallback"}
        result = st.build_status([self.mikoma], fallback)
        self.assertIn("Brand New Doc", result["doc_types"])
        #nothing shows the Received field can hold it (not in either option list,
        #not ticked on any item), so it's unknown — same rule as Attic Stock
        self.assertEqual(result["rows"][0]["docs"]["Brand New Doc"], st.UNKNOWN)
        self.assertEqual(result["rows"][0]["docs"]["Warranty"], st.RECEIVED)
        self.assertTrue(any("built-in list" in w for w in result["warnings"]))


class GuessDocType(unittest.TestCase):

    LABELS = load_fixture()["doc_types"]["required"]

    def test_real_filenames(self):
        expected = {
            "Report_016555.pdf": None,                          #combined PDF, can't tell
            "25-020-G - Cleaning - FLW.pdf": "DGC Final Lien Waiver",
            "New York Painters - Warranty Letter.pdf": "Warranty",
            "WC Finisher - FLW.pdf": "DGC Final Lien Waiver",
            "Warranty Form Joe & The Juice .pdf": "Warranty",
            "Mikoma Electric LLC warranty letter 296 Wythe.pdf": "Warranty",
            "296 Wythe Ave_E set as build.pdf": "As Built Drawings",
            "296 Wythe EL As built.pdf": "As Built Drawings",
            "EL permit Complete closed 296 Wythe.pdf": "Building Department Signoff",
            "296 Wythe FLW.pdf": "DGC Final Lien Waiver",
            "K-Tech - Sprrinkler - Warranty.pdf": "Warranty",
            "K-Tech - Plumbing - Warranty.pdf": "Warranty",
        }
        for name, label in expected.items():
            self.assertEqual(guess_doc_type(name, self.LABELS), label, name)

    def test_client_lien_waiver(self):
        self.assertEqual(guess_doc_type("Client FLW 296 Wythe.pdf", self.LABELS), "Client Final Lien Waiver")

    def test_om_manuals(self):
        for name in ("HVAC O&M Manual.pdf", "o&m.pdf", "RTU O & M binder.pdf", "O and M - Plumbing.pdf",
                     "Operation/Maintenance Manual.pdf", "Operation and Maintenance.pdf",
                     "Operations & Maintenance Data.pdf", "Lighting Maintenance Manual.pdf"):
            self.assertEqual(guess_doc_type(name, self.LABELS), "O&M Manuals", name)

    def test_ocip(self):
        for name in ("OCIP closeout letter.pdf", "25-056-G_ocip_closeout.pdf", "Proof of OCIP.pdf"):
            self.assertEqual(guess_doc_type(name, self.LABELS), "Proof of OCIP Closeout", name)

    def test_certificate_of_compliance(self):
        for name in ("Certificate of Compliance - Sprinkler.pdf", "Electrical COC.pdf", "coc_296_wythe.pdf",
                     "Certificates of Compliance.pdf", "Third Party Inspection.pdf", "3rd-party report.pdf"):
            self.assertEqual(guess_doc_type(name, self.LABELS), "Third Party Certificate of Compliance", name)

    def test_new_rules_have_no_false_hits(self):
        for name in ("Coconut Grove photos.pdf", "Docket 4411.pdf", "Ocean Ave elevation.pdf",
                     "Room schedule.pdf", "Maintenance log.pdf"):
            self.assertIsNone(guess_doc_type(name, self.LABELS), name)

    def test_warranty_misspellings_run_together_and_guarantee(self):
        for name in ("waranty.pdf", "Warrenty letter.pdf", "Plumbing warrantee.pdf", "Roof Warranties.pdf",
                     "24066GSubWarrantyFormCompPlumb20251008.pdf",       #real, run together
                     "Letter of Guarantee.pdf", "guarantee - HVAC.pdf"):
            self.assertEqual(guess_doc_type(name, self.LABELS), "Warranty", name)

    def test_bare_and_install_manuals(self):
        for name in ("Manual.pdf", "Install Manual.pdf", "operation manual.pdf", "Owner Manuals.pdf"):
            self.assertEqual(guess_doc_type(name, self.LABELS), "O&M Manuals", name)

    def test_hvac_manual_j_d_s_are_not_om(self):
        for name in ("Manual J.pdf", "Manual-J Load Calc.pdf", "manual_d duct design.pdf",
                     "RTU-1 Manual S.pdf", "Manual J D S calcs.pdf", "HVAC manual j report.pdf"):
            self.assertIsNone(guess_doc_type(name, self.LABELS), name)
        #...while real manuals that merely start with j/d/s words still match
        for name in ("Manual Daikin RTU.pdf", "Install Manual Sprinkler.pdf", "Manual - Jacuzzi.pdf"):
            self.assertEqual(guess_doc_type(name, self.LABELS), "O&M Manuals", name)

    def test_ab_sheet_number_as_whole_token(self):
        for name in ("AB-1.pdf", "AB 1.pdf", "AB1.pdf", "296 Wythe AB-2.pdf"):
            self.assertEqual(guess_doc_type(name, self.LABELS), "As Built Drawings", name)

    def test_extended_rules_have_no_false_hits(self):
        for name in ("Search warrant.pdf", "Guaranteed delivery date.pdf", "Manually signed.pdf",
                     "Lab-1 results.pdf", "ABC-1.pdf", "AB-1A.pdf", "Slab 1 pour.pdf", "Tab 1.pdf",
                     "Abbott 12.pdf", "Emanuel invoice.pdf"):
            self.assertIsNone(guess_doc_type(name, self.LABELS), name)

    def test_warranty_plus_manual_is_combined(self):
        self.assertCountEqual(matching_doc_types("Warranty and O&M Manual.pdf", self.LABELS),
                              ["Warranty", "O&M Manuals"])
        self.assertIsNone(guess_doc_type("Warranty and O&M Manual.pdf", self.LABELS))

    def test_file_naming_several_types_is_not_forced_into_one(self):
        name = "Closeout package - FLW and Warranty.pdf"
        self.assertCountEqual(matching_doc_types(name, self.LABELS), ["DGC Final Lien Waiver", "Warranty"])
        self.assertIsNone(guess_doc_type(name, self.LABELS))

    def test_only_labels_from_the_tool(self):
        self.assertIsNone(guess_doc_type("Warranty.pdf", ["DGC Final Lien Waiver"]))
        self.assertIsNone(guess_doc_type("Warranty.pdf", []))

    def test_no_false_hit_on_ampersand_names(self):
        self.assertIsNone(guess_doc_type("Joe & The Juice photos.pdf", self.LABELS))


class FetchHelpers(unittest.TestCase):

    @staticmethod
    def _resp(status, body, total=None):
        r = mock.Mock(status_code=status, headers={"Total": str(total)} if total is not None else {})
        r.json.return_value = body
        return r

    def test_get_file_url_finds_file_by_id(self):
        from closeout import procore_fetch as pf
        item = {"custom_fields": {config.FIELD_FILES: {"value": [
            {"id": 111, "label": "a.pdf", "url": "https://storage.procore.com/a?sig=1"},
            {"id": 222, "label": "b.pdf", "url": "https://storage.procore.com/b?sig=2"}]}}}
        with mock.patch.object(pf, "procoreGet", return_value=self._resp(200, item)):
            self.assertEqual(pf.get_file_url("71927", 1, 2, "222"), "https://storage.procore.com/b?sig=2")
            self.assertIsNone(pf.get_file_url("71927", 1, 2, 999))
        with mock.patch.object(pf, "procoreGet", return_value=self._resp(404, {})):
            self.assertIsNone(pf.get_file_url("71927", 1, 2, 111))
        with mock.patch.object(pf, "procoreGet", return_value=self._resp(403, {})):
            with self.assertRaises(CloseoutFetchError):
                pf.get_file_url("71927", 1, 2, 111)

    def test_get_projects_includes_inactive_active_first(self):
        from closeout import procore_fetch as pf
        rows = [{"id": 1, "name": "Old", "project_number": "24-025-G", "active": False},
                {"id": 2, "name": "New", "project_number": "25-069-G", "active": True},
                {"id": 3, "name": "Mid", "project_number": "25-020-G", "active": False}]
        with mock.patch.object(pf, "procoreGet", return_value=self._resp(200, rows, total=3)) as g:
            out = pf.get_projects("71927")
        self.assertEqual(g.call_args.kwargs["params"]["filters[by_status]"], "All")
        self.assertEqual([p["id"] for p in out], [2, 3, 1])
        self.assertEqual(out[0], {"id": 2, "name": "New", "number": "25-069-G", "active": True})


class ServiceAndRoute(unittest.TestCase):

    def setUp(self):
        self.fx = load_fixture()
        from routes.closeout import closeout_bp
        app = Flask(__name__)
        app.register_blueprint(closeout_bp)   #blueprint only: no API-key hook, no .env
        self.client = app.test_client()

    def test_service_uses_fetchers(self):
        with mock.patch.object(st, "get_closeout_items", return_value=self.fx["items"]) as gi, \
             mock.patch.object(st, "get_doc_type_labels", return_value=self.fx["doc_types"]):
            result = st.get_closeout_status("3112630")
        gi.assert_called_once_with(config.DEFAULT_COMPANY_ID, "3112630", tokens=None)
        self.assertEqual(result["project_id"], "3112630")
        self.assertEqual(len(result["rows"]), 9)

    def test_route_ok(self):
        payload = st.build_status(self.fx["items"], self.fx["doc_types"])
        with mock.patch("routes.closeout.get_closeout_status", return_value=payload) as svc:
            resp = self.client.post("/closeout/status", json={"project_id": 3112630, "company_id": 71927})
        self.assertEqual(resp.status_code, 200)
        svc.assert_called_once_with(3112630, company_id=71927)
        body = resp.get_data(as_text=True)
        self.assertEqual(len(resp.get_json()["rows"]), 9)
        self.assertNotIn("http", body)
        self.assertNotIn("sig=", body)

    def test_route_missing_project(self):
        self.assertEqual(self.client.post("/closeout/status", json={}).status_code, 400)

    def test_route_not_signed_in(self):
        with mock.patch("routes.closeout.get_closeout_status", side_effect=PermissionError("Not signed in")):
            self.assertEqual(self.client.post("/closeout/status", json={"project_id": 1}).status_code, 401)

    def test_route_500_body_has_no_traceback(self):
        def boom(*a, **k):
            return {}["custom_field_294896"]          #a real KeyError with a real stack
        with mock.patch("routes.closeout.get_closeout_status", side_effect=boom), \
             self.assertLogs(self.client.application.logger, level="ERROR") as logs:
            resp = self.client.post("/closeout/status", json={"project_id": 1})
        self.assertEqual(resp.status_code, 500)
        body = resp.get_data(as_text=True)
        self.assertEqual(set(resp.get_json()), {"error"})            #only the error message
        for leak in ("Traceback", 'File "', "line ", "routes", "closeout\\", "closeout/"):
            self.assertNotIn(leak, body)
        #...while the server log DOES get the full traceback
        self.assertIn("Traceback", "\n".join(logs.output))

    def test_mock_mode_when_enabled(self):
        with mock.patch.dict(os.environ, {"CLOSEOUT_MOCK_ENABLED": "1"}):
            resp = self.client.post("/closeout/status", json={"mock": True})
        self.assertEqual(resp.status_code, 200)
        body = resp.get_json()
        self.assertTrue(body["mock"])
        self.assertEqual(len(body["rows"]), 9)
        text = resp.get_data(as_text=True)
        self.assertNotIn("storage.procore.com", text)
        self.assertNotIn("sig=", text)
        #the real URL of K-Tech's Close Out-8, copied from the browser
        ktech = next(r for r in body["rows"] if r["id"] == 6796005)
        self.assertEqual(ktech["procore_url"],
                         "https://app.procore.com/webclients/host/companies/71927/projects/3112630"
                         "/tools/generic-tool/details/6796005?tool_id=305682&subtab=item")
        self.assertTrue(all(r["procore_url"].endswith(f"/details/{r['id']}?tool_id=305682&subtab=item")
                            for r in body["rows"]))

    def test_mock_mode_off_by_default(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CLOSEOUT_MOCK_ENABLED", None)
            resp = self.client.post("/closeout/status", json={"mock": True})
        self.assertEqual(resp.status_code, 400)

    def test_mock_mode_ignores_host_header(self):
        #localhost Host no longer unlocks it; only the env var does
        with mock.patch.dict(os.environ, {"CLOSEOUT_MOCK_ENABLED": "0"}):
            resp = self.client.post("/closeout/status", json={"mock": True},
                                    headers={"Host": "localhost:5000"})
        self.assertEqual(resp.status_code, 400)

    def test_projects_route(self):
        projects = [{"id": 1, "name": "A", "number": "25-001-G", "active": True},
                    {"id": 2, "name": "B", "number": "24-001-G", "active": False}]
        with mock.patch("routes.closeout.get_projects", return_value=projects) as gp:
            resp = self.client.get("/closeout/projects")
        self.assertEqual(resp.status_code, 200)
        gp.assert_called_once_with(config.DEFAULT_COMPANY_ID)
        self.assertEqual(resp.get_json()["projects"], projects)

    def test_file_redirects_to_fresh_url_without_caching(self):
        signed = "https://storage.procore.com/api/v5/files/us1/x?sig=abc"
        with mock.patch("routes.closeout.get_file_url", return_value=signed) as gf:
            resp = self.client.get("/closeout/file/3112630/6795895/111")
        gf.assert_called_once_with(config.DEFAULT_COMPANY_ID, 3112630, 6795895, 111)
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp.headers["Location"], signed)
        self.assertEqual(resp.headers["Cache-Control"], "no-store")
        self.assertEqual(resp.headers["Referrer-Policy"], "no-referrer")
        self.assertNotIn("sig=", resp.get_data(as_text=True))       #only in the header, never the body

    def test_file_not_on_item(self):
        with mock.patch("routes.closeout.get_file_url", return_value=None):
            self.assertEqual(self.client.get("/closeout/file/1/2/3").status_code, 404)

    def test_file_not_signed_in(self):
        with mock.patch("routes.closeout.get_file_url", side_effect=PermissionError("Not signed in")):
            self.assertEqual(self.client.get("/closeout/file/1/2/3").status_code, 401)

    def test_route_procore_error(self):
        with mock.patch("routes.closeout.get_closeout_status", side_effect=CloseoutFetchError("HTTP 403")):
            resp = self.client.post("/closeout/status", json={"project_id": 1})
        self.assertEqual(resp.status_code, 502)
        self.assertIn("403", resp.get_json()["error"])



#---------------------------------------------------------------------------
#Step 2: labels, add-only Received writes, preview, label route

#the Received field's real LOV ids (company 71927, read 2026-11-24)
RECEIVED_IDS = {"As Built Drawings": 256231, "Building Department Signoff": 256230,
                "Client Final Lien Waiver": 256229, "DGC Final Lien Waiver": 256228,
                "O&M Manuals": 256227, "Proof of OCIP Closeout": 726323,
                "Third Party Certificate of Compliance": 256226, "Warranty": 256225}
CO3_ITEM, CO3_FILE = 6795905, 5650544129     #Close Out-3: Warranty missing, only file = Report_016555.pdf


def fixture_item(item_id):
    return copy.deepcopy(next(i for i in load_fixture()["items"] if i["id"] == item_id))


def fresh_db():
    return os.path.join(tempfile.mkdtemp(prefix="closeout_lbl_"), "labels.db")


class LabelStore(unittest.TestCase):

    def test_creates_file_and_table_on_first_use(self):
        db = fresh_db()
        self.assertFalse(os.path.exists(db))
        self.assertEqual(file_labels.get_project_labels("1", db_path=db), {})
        self.assertTrue(os.path.exists(db))

    def test_save_upsert_and_read_back(self):
        db = fresh_db()
        a = file_labels.save_label(1, 2, 99, "x.pdf", ["Warranty", "Warranty", "DGC Final Lien Waiver"], "Tim", db_path=db)
        self.assertEqual(a["doc_types"], ["Warranty", "DGC Final Lien Waiver"])     #deduped, order kept
        self.assertEqual((a["file_id"], a["project_id"], a["item_id"], a["labeled_by"]), ("99", "1", "2", "Tim"))
        self.assertTrue(a["labeled_at"].endswith("Z"))
        b = file_labels.save_label(1, 2, 99, "x.pdf", [], "Sam", db_path=db)       #un-tag everything
        self.assertEqual((b["doc_types"], b["labeled_by"]), ([], "Sam"))
        self.assertEqual(list(file_labels.get_project_labels(1, db_path=db)), ["99"])
        self.assertEqual(file_labels.get_project_labels(2, db_path=db), {})


class LabelsInStatus(unittest.TestCase):

    def setUp(self):
        self.fx = load_fixture()

    def build(self, labels):
        return st.build_status(self.fx["items"], self.fx["doc_types"], labels)

    def test_without_labels_combined_pdf_is_unclassified(self):
        row = row_by_number(self.build({}), "Close Out-3")
        self.assertEqual(row["docs"]["Warranty"], st.MISSING)
        self.assertEqual(row["unclassified_files"], [{"id": CO3_FILE, "label": "Report_016555.pdf"}])

    def test_label_overrides_guess_and_is_never_unclassified(self):
        labels = {str(CO3_FILE): {"doc_types": ["Warranty", "DGC Final Lien Waiver"], "labeled_by": "Tim",
                                  "labeled_at": "2026-11-24T00:00:00Z"}}
        row = row_by_number(self.build(labels), "Close Out-3")
        f = row["files"][0]
        self.assertTrue(f["labeled"])
        self.assertEqual(f["doc_types"], ["Warranty", "DGC Final Lien Waiver"])
        self.assertIsNone(f["guessed_type"])                  #two types -> no single guess
        self.assertEqual(row["unclassified_files"], [])
        self.assertEqual(row["docs"]["Warranty"], st.LIKELY_RECEIVED)   #label says it's there; not ticked yet
        self.assertFalse(row["flags"]["closed_incomplete"])
        self.assertTrue(row["flags"]["unconfirmed"])

    def test_single_type_label_replaces_filename_guess(self):
        #"New York Painters - Warranty Letter.pdf" guesses Warranty; a human says it's the FLW
        labels = {"5550732751": {"doc_types": ["DGC Final Lien Waiver"]}}
        f = row_by_number(self.build(labels), "Close Out-5")["files"][0]
        self.assertEqual((f["guessed_type"], f["doc_types"], f["labeled"]),
                         ("DGC Final Lien Waiver", ["DGC Final Lien Waiver"], True))

    def test_empty_label_means_none_of_these_and_not_unclassified(self):
        labels = {str(CO3_FILE): {"doc_types": []}}
        row = row_by_number(self.build(labels), "Close Out-3")
        self.assertEqual(row["unclassified_files"], [])
        self.assertEqual(row["docs"]["Warranty"], st.MISSING)
        self.assertEqual(row["files"][0]["doc_types"], [])

    def test_ignored_types_in_a_label_are_dropped(self):
        labels = {str(CO3_FILE): {"doc_types": ["Attic Stock", "Warranty"]}}
        self.assertEqual(row_by_number(self.build(labels), "Close Out-3")["files"][0]["doc_types"], ["Warranty"])

    def test_payload_lists_receivable_doc_types(self):
        self.assertIn("Warranty", self.build({})["receivable"])
        self.assertNotIn("Attic Stock", self.build({})["receivable"])


class AddOnlyPlan(unittest.TestCase):

    def test_adds_new_keeps_existing(self):
        item = fixture_item(CO3_ITEM)          #ticked: Client FLW, DGC FLW
        plan = pw.plan_received_update(item, ["Warranty", "DGC Final Lien Waiver"], RECEIVED_IDS)
        self.assertEqual(plan["add"], ["Warranty"])
        self.assertEqual(plan["already"], ["DGC Final Lien Waiver"])
        current = [i for i, _ in pw.received_entries(item)]
        self.assertEqual(plan["ids"], current + [256225])

    def test_unticking_in_the_label_never_removes(self):
        item = fixture_item(CO3_ITEM)
        plan = pw.plan_received_update(item, [], RECEIVED_IDS)
        self.assertEqual(plan["add"], [])
        self.assertEqual(plan["ids"], [i for i, _ in pw.received_entries(item)])

    def test_not_receivable_and_ignored(self):
        plan = pw.plan_received_update(fixture_item(CO3_ITEM), ["Brand New Doc", "Attic Stock"], RECEIVED_IDS)
        self.assertEqual((plan["add"], plan["not_receivable"]), ([], ["Brand New Doc"]))


class AddReceivedWrite(unittest.TestCase):

    def resp(self, status, body):
        r = mock.Mock(status_code=status)
        r.json.return_value = body
        return r

    def test_rereads_and_merges_what_is_there_now(self):
        #between the dry run and the write someone ticked Warranty AND As Built in Procore:
        #the write must keep both and add only what's still new
        fresh = fixture_item(CO3_ITEM)
        fresh["custom_fields"][config.FIELD_RECEIVED]["value"] += [{"id": 256225, "label": "Warranty"},
                                                                    {"id": 256231, "label": "As Built Drawings"}]
        after = copy.deepcopy(fresh)
        after["custom_fields"][config.FIELD_RECEIVED]["value"].append({"id": 256230, "label": "Building Department Signoff"})
        with mock.patch.object(pw, "get_item", return_value=fresh) as gi, \
             mock.patch.object(pw, "procorePatch", return_value=self.resp(200, after)) as patch:
            plan, item_after = pw.add_received("71927", 3112630, CO3_ITEM,
                                               ["Warranty", "Building Department Signoff"], RECEIVED_IDS)
        gi.assert_called_once()
        sent = patch.call_args.args[2]["generic_tool_item"][config.FIELD_RECEIVED]
        self.assertEqual(sorted(sent), sorted([256229, 256228, 256225, 256231, 256230]))
        self.assertEqual(plan["add"], ["Building Department Signoff"])
        self.assertIs(item_after, after)

    def test_nothing_new_means_no_patch(self):
        with mock.patch.object(pw, "get_item", return_value=fixture_item(CO3_ITEM)), \
             mock.patch.object(pw, "procorePatch") as patch:
            plan, _ = pw.add_received("71927", 1, CO3_ITEM, ["DGC Final Lien Waiver"], RECEIVED_IDS)
        patch.assert_not_called()
        self.assertEqual(plan["add"], [])

    def test_failed_patch_raises(self):
        with mock.patch.object(pw, "get_item", return_value=fixture_item(CO3_ITEM)), \
             mock.patch.object(pw, "procorePatch", return_value=self.resp(403, {})):
            with self.assertRaises(CloseoutFetchError):
                pw.add_received("71927", 1, CO3_ITEM, ["Warranty"], RECEIVED_IDS)

    def test_patch_that_silently_ignores_the_change_raises(self):
        unchanged = fixture_item(CO3_ITEM)
        with mock.patch.object(pw, "get_item", return_value=fixture_item(CO3_ITEM)), \
             mock.patch.object(pw, "procorePatch", return_value=self.resp(200, unchanged)):
            with self.assertRaises(CloseoutFetchError):
                pw.add_received("71927", 1, CO3_ITEM, ["Warranty"], RECEIVED_IDS)


class LabelRouteSetup:
    #shared setUp for the label/preview route tests (a mixin, so its tests aren't inherited)

    def setUp(self):
        from routes import closeout as rc
        self.rc = rc
        self.fx = load_fixture()
        app = Flask(__name__)
        app.register_blueprint(rc.closeout_bp)
        self.client = app.test_client()
        file_labels.DB_PATH = fresh_db()
        self.patches = [
            mock.patch.object(rc, "get_doc_type_labels", return_value=self.fx["doc_types"]),
            mock.patch.object(rc, "get_received_option_ids", return_value=RECEIVED_IDS),
            mock.patch.object(rc, "get_item", return_value=fixture_item(CO3_ITEM)),
            mock.patch.object(rc, "get_current_user_name", return_value="Tim Tester"),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()

    def body(self, **kw):
        b = {"project_id": 3112630, "item_id": CO3_ITEM, "file_id": CO3_FILE,
             "doc_types": ["Warranty", "DGC Final Lien Waiver"]}
        b.update(kw)
        return b


class LabelAndPreviewRoutes(LabelRouteSetup, unittest.TestCase):

    def test_dry_run_reports_and_writes_nothing(self):
        with mock.patch.object(self.rc, "update_received") as add:
            resp = self.client.post("/closeout/label", json=self.body(dry_run=True))
        self.assertEqual(resp.status_code, 200)
        j = resp.get_json()
        self.assertEqual((j["will_add"], j["already_received"]), (["Warranty"], ["DGC Final Lien Waiver"]))
        add.assert_not_called()
        self.assertIsNone(file_labels.get_label(CO3_FILE))

    def test_must_say_dry_run_or_confirm(self):
        self.assertEqual(self.client.post("/closeout/label", json=self.body()).status_code, 400)
        self.assertEqual(self.client.post("/closeout/label", json=self.body(dry_run=True, confirm=True)).status_code, 400)

    def test_confirm_saves_label_writes_and_returns_row(self):
        after = fixture_item(CO3_ITEM)
        after["custom_fields"][config.FIELD_RECEIVED]["value"].append({"id": 256225, "label": "Warranty"})
        plan = {"add": ["Warranty"], "already": ["DGC Final Lien Waiver"], "not_receivable": [],
                "remove": [], "not_ticked": [], "ids": []}
        with mock.patch.object(self.rc, "update_received", return_value=(plan, after)) as add:
            resp = self.client.post("/closeout/label", json=self.body(confirm=True))
        self.assertEqual(resp.status_code, 200)
        j = resp.get_json()
        add.assert_called_once_with("71927", 3112630, CO3_ITEM, ["Warranty", "DGC Final Lien Waiver"], RECEIVED_IDS, [])
        self.assertTrue(j["procore"]["ok"])
        self.assertEqual(j["procore"]["added"], ["Warranty"])
        self.assertEqual(j["label"]["labeled_by"], "Tim Tester")
        self.assertEqual(j["row"]["docs"]["Warranty"], st.RECEIVED)
        self.assertEqual(j["row"]["unclassified_files"], [])
        self.assertTrue(j["row"]["files"][0]["labeled"])
        self.assertNotIn("storage.procore.com", resp.get_data(as_text=True))

    def test_procore_failure_keeps_label_and_says_so(self):
        with mock.patch.object(self.rc, "update_received", side_effect=CloseoutFetchError("Procore returned HTTP 403 updating item")), \
             self.assertLogs(self.client.application.logger, level="ERROR"):
            resp = self.client.post("/closeout/label", json=self.body(confirm=True))
        self.assertEqual(resp.status_code, 200)
        j = resp.get_json()
        self.assertFalse(j["procore"]["ok"])
        self.assertIn("403", j["procore"]["error"])
        self.assertEqual(file_labels.get_label(CO3_FILE)["doc_types"], ["Warranty", "DGC Final Lien Waiver"])
        self.assertEqual(j["row"]["docs"]["Warranty"], st.LIKELY_RECEIVED)   #labeled, not ticked

    def test_unknown_doc_type_rejected(self):
        resp = self.client.post("/closeout/label", json=self.body(confirm=True, doc_types=["Pizza"]))
        self.assertEqual(resp.status_code, 400)

    def test_file_not_on_item(self):
        resp = self.client.post("/closeout/label", json=self.body(confirm=True, file_id=123))
        self.assertEqual(resp.status_code, 404)
        self.assertIsNone(file_labels.get_label(123))

    #--- preview

    def stream(self, content_type, data=b"%PDF-1.7 hello"):
        r = mock.Mock(status_code=200, headers={"Content-Type": content_type, "Content-Length": str(len(data))})
        r.iter_content.return_value = [data]
        return r

    def test_preview_streams_pdf_without_url(self):
        f = {"id": 5, "label": "Warranty.pdf", "url": "https://storage.procore.com/x?sig=abc"}
        with mock.patch.object(self.rc, "get_file", return_value=f), \
             mock.patch.object(self.rc.requests, "get", return_value=self.stream("application/pdf")) as get:
            resp = self.client.get("/closeout/file/1/2/5/content")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data, b"%PDF-1.7 hello")
        self.assertEqual(resp.mimetype, "application/pdf")
        self.assertTrue(resp.headers["Content-Disposition"].startswith("inline"))
        self.assertEqual(resp.headers["Cache-Control"], "no-store")
        self.assertEqual(resp.headers["X-Content-Type-Options"], "nosniff")
        self.assertNotIn("Authorization", get.call_args.kwargs.get("headers") or {})   #no token to S3
        self.assertNotIn("sig=", str(dict(resp.headers)))

    def test_preview_refuses_html_and_unknown_types(self):
        for label, ctype in (("evil.html", "text/html"), ("notes.docx", "application/octet-stream")):
            f = {"id": 5, "label": label, "url": "https://storage.procore.com/x?sig=abc"}
            with mock.patch.object(self.rc, "get_file", return_value=f), \
                 mock.patch.object(self.rc.requests, "get") as get:
                resp = self.client.get("/closeout/file/1/2/5/content")
            self.assertEqual(resp.status_code, 415, label)
            get.assert_not_called()

    def test_preview_refuses_pdf_name_with_html_content(self):
        f = {"id": 5, "label": "looks-fine.pdf", "url": "https://storage.procore.com/x?sig=abc"}
        with mock.patch.object(self.rc, "get_file", return_value=f), \
             mock.patch.object(self.rc.requests, "get", return_value=self.stream("text/html")):
            self.assertEqual(self.client.get("/closeout/file/1/2/5/content").status_code, 415)

    def test_preview_file_gone(self):
        with mock.patch.object(self.rc, "get_file", return_value=None):
            self.assertEqual(self.client.get("/closeout/file/1/2/5/content").status_code, 404)


class ApiKeyExemption(unittest.TestCase):

    def test_content_needs_key_but_redirect_does_not(self):
        import server
        client = server.app.test_client()
        self.assertEqual(client.get("/closeout/file/1/2/3/content").get_json(), {"error": "Unauthorized"})
        with mock.patch("routes.closeout.get_file_url", return_value=None):
            resp = client.get("/closeout/file/1/2/3")
        self.assertEqual(resp.status_code, 404)          #reached the route, not the key check


class ExplicitRemoval(unittest.TestCase):
    #Close Out-3 has Client FLW + DGC FLW ticked (ids 256229, 256228)

    def resp(self, status, body):
        r = mock.Mock(status_code=status)
        r.json.return_value = body
        return r

    def test_plan_removes_only_what_is_named(self):
        item = fixture_item(CO3_ITEM)
        plan = pw.plan_received_update(item, ["Warranty"], RECEIVED_IDS, remove=["Client Final Lien Waiver"])
        self.assertEqual((plan["add"], plan["remove"]), (["Warranty"], ["Client Final Lien Waiver"]))
        self.assertEqual(plan["ids"], [256228, 256225])           #DGC kept, Client gone, Warranty added

    def test_plan_without_remove_never_drops(self):
        item = fixture_item(CO3_ITEM)
        plan = pw.plan_received_update(item, [], RECEIVED_IDS)          #file un-tagged of everything
        self.assertEqual(sorted(plan["ids"]), [256228, 256229])
        self.assertEqual(plan["remove"], [])

    def test_plan_remove_of_unticked_is_a_noop(self):
        plan = pw.plan_received_update(fixture_item(CO3_ITEM), [], RECEIVED_IDS, remove=["Warranty"])
        self.assertEqual((plan["remove"], plan["not_ticked"]), ([], ["Warranty"]))
        self.assertEqual(sorted(plan["ids"]), [256228, 256229])

    def test_write_rereads_and_keeps_options_ticked_meanwhile(self):
        #after the dry run someone ticked As Built in Procore. removing Client FLW must keep it.
        fresh = fixture_item(CO3_ITEM)
        fresh["custom_fields"][config.FIELD_RECEIVED]["value"].append({"id": 256231, "label": "As Built Drawings"})
        after = copy.deepcopy(fresh)
        after["custom_fields"][config.FIELD_RECEIVED]["value"] = [
            {"id": 256228, "label": "DGC Final Lien Waiver"}, {"id": 256231, "label": "As Built Drawings"}]
        with mock.patch.object(pw, "get_item", return_value=fresh), \
             mock.patch.object(pw, "procorePatch", return_value=self.resp(200, after)) as patch:
            plan, _ = pw.update_received("71927", 1, CO3_ITEM, [], RECEIVED_IDS, remove=["Client Final Lien Waiver"])
        sent = patch.call_args.args[2]["generic_tool_item"][config.FIELD_RECEIVED]
        self.assertEqual(sorted(sent), [256228, 256231])
        self.assertEqual(plan["remove"], ["Client Final Lien Waiver"])

    def test_write_fails_loudly_if_procore_keeps_the_option(self):
        with mock.patch.object(pw, "get_item", return_value=fixture_item(CO3_ITEM)), \
             mock.patch.object(pw, "procorePatch", return_value=self.resp(200, fixture_item(CO3_ITEM))):
            with self.assertRaises(CloseoutFetchError):
                pw.update_received("71927", 1, CO3_ITEM, [], RECEIVED_IDS, remove=["Client Final Lien Waiver"])

    def test_add_received_wrapper_never_removes(self):
        with mock.patch.object(pw, "get_item", return_value=fixture_item(CO3_ITEM)), \
             mock.patch.object(pw, "procorePatch") as patch:
            plan, _ = pw.add_received("71927", 1, CO3_ITEM, [], RECEIVED_IDS)
        patch.assert_not_called()
        self.assertEqual(plan["remove"], [])


class RemovalRoute(LabelRouteSetup, unittest.TestCase):
    #same setUp as LabelAndPreviewRoutes (fixture item, temp label DB, mocked Procore reads)

    OTHER_FILE = 777000111

    def item_with_second_file(self):
        item = fixture_item(CO3_ITEM)
        item["custom_fields"][config.FIELD_FILES]["value"].append({"id": self.OTHER_FILE, "label": "Client FLW signed.pdf"})
        return item

    def test_dry_run_lists_checked_and_unchecked_separately(self):
        resp = self.client.post("/closeout/label", json=self.body(
            dry_run=True, doc_types=["Warranty"], remove_received=["Client Final Lien Waiver"]))
        j = resp.get_json()
        self.assertEqual((j["will_add"], j["will_remove"]), (["Warranty"], ["Client Final Lien Waiver"]))
        self.assertEqual(j["remove_conflicts"], [])

    def test_confirm_passes_exactly_the_remove_list(self):
        plan = {"add": [], "already": [], "not_receivable": [], "remove": ["Client Final Lien Waiver"],
                "not_ticked": [], "ids": []}
        with mock.patch.object(self.rc, "update_received", return_value=(plan, fixture_item(CO3_ITEM))) as upd:
            resp = self.client.post("/closeout/label", json=self.body(
                confirm=True, doc_types=["DGC Final Lien Waiver"], remove_received=["Client Final Lien Waiver"]))
        self.assertEqual(resp.status_code, 200)
        upd.assert_called_once_with("71927", 3112630, CO3_ITEM, ["DGC Final Lien Waiver"], RECEIVED_IDS,
                                    ["Client Final Lien Waiver"])
        self.assertEqual(resp.get_json()["procore"]["removed"], ["Client Final Lien Waiver"])

    def test_untagging_without_remove_list_sends_no_removal(self):
        plan = {"add": [], "already": [], "not_receivable": [], "remove": [], "not_ticked": [], "ids": []}
        with mock.patch.object(self.rc, "update_received", return_value=(plan, fixture_item(CO3_ITEM))) as upd:
            self.client.post("/closeout/label", json=self.body(confirm=True, doc_types=[]))
        self.assertEqual(upd.call_args.args[5], [])

    def test_label_and_remove_same_doc_rejected(self):
        resp = self.client.post("/closeout/label", json=self.body(
            dry_run=True, doc_types=["Warranty"], remove_received=["Warranty"]))
        self.assertEqual(resp.status_code, 400)

    def test_remove_list_must_be_known_labels(self):
        resp = self.client.post("/closeout/label", json=self.body(dry_run=True, remove_received=["Pizza"]))
        self.assertEqual(resp.status_code, 400)
        resp = self.client.post("/closeout/label", json=self.body(dry_run=True, remove_received="Warranty"))
        self.assertEqual(resp.status_code, 400)

    def test_conflict_needs_extra_confirmation(self):
        #another file on the same item is labeled Client FLW
        file_labels.save_label(3112630, CO3_ITEM, self.OTHER_FILE, "Client FLW signed.pdf",
                               ["Client Final Lien Waiver"], "Sam")
        body = self.body(doc_types=["Warranty"], remove_received=["Client Final Lien Waiver"])
        with mock.patch.object(self.rc, "get_item", return_value=self.item_with_second_file()), \
             mock.patch.object(self.rc, "update_received") as upd:
            dry = self.client.post("/closeout/label", json=dict(body, dry_run=True)).get_json()
            self.assertEqual(dry["remove_conflicts"],
                             [{"doc": "Client Final Lien Waiver", "files": ["Client FLW signed.pdf"]}])
            blocked = self.client.post("/closeout/label", json=dict(body, confirm=True))
            self.assertEqual(blocked.status_code, 409)
            upd.assert_not_called()
            self.assertIsNone(file_labels.get_label(CO3_FILE))          #nothing saved either
            upd.return_value = ({"add": ["Warranty"], "already": [], "not_receivable": [],
                                 "remove": ["Client Final Lien Waiver"], "not_ticked": [], "ids": []},
                                fixture_item(CO3_ITEM))
            ok = self.client.post("/closeout/label", json=dict(body, confirm=True, acknowledge_conflicts=True))
        self.assertEqual(ok.status_code, 200)
        upd.assert_called_once()

    def test_label_on_a_file_no_longer_attached_is_not_a_conflict(self):
        file_labels.save_label(3112630, CO3_ITEM, self.OTHER_FILE, "gone.pdf", ["Client Final Lien Waiver"], "Sam")
        dry = self.client.post("/closeout/label", json=self.body(
            dry_run=True, doc_types=[], remove_received=["Client Final Lien Waiver"])).get_json()
        self.assertEqual(dry["remove_conflicts"], [])

if __name__ == "__main__":
    unittest.main()


class LabelsUnavailableFallback(LabelRouteSetup, unittest.TestCase):
    #labels.db can't be opened (here: its path is a directory) -> the tracker
    #still works on filename guesses; saving a label is refused before Procore

    def setUp(self):
        super().setUp()
        file_labels.DB_PATH = tempfile.mkdtemp(prefix="closeout_baddb_")   #a folder, not a file

    def test_store_raises_one_exception_type(self):
        with self.assertRaises(file_labels.LabelsUnavailable):
            file_labels.get_project_labels(1)
        with self.assertRaises(file_labels.LabelsUnavailable):
            file_labels.save_label(1, 2, 3, "x.pdf", ["Warranty"], "Tim")

    def test_status_falls_back_to_guesses_with_warning(self):
        with mock.patch.object(st, "get_closeout_items", return_value=self.fx["items"]), \
             mock.patch.object(st, "get_doc_type_labels", return_value=self.fx["doc_types"]), \
             self.assertLogs("closeout.status", level="WARNING"):
            result = st.get_closeout_status("3112630")
        self.assertEqual(len(result["rows"]), 9)
        self.assertFalse(result["labels_available"])
        self.assertIn(st.LABELS_UNAVAILABLE_WARNING, result["warnings"])
        row = row_by_number(result, "Close Out-3")
        self.assertEqual(row["unclassified_files"], [{"id": CO3_FILE, "label": "Report_016555.pdf"}])

    def test_status_ok_says_labels_available(self):
        file_labels.DB_PATH = fresh_db()
        with mock.patch.object(st, "get_closeout_items", return_value=self.fx["items"]), \
             mock.patch.object(st, "get_doc_type_labels", return_value=self.fx["doc_types"]):
            result = st.get_closeout_status("3112630")
        self.assertTrue(result["labels_available"])
        self.assertNotIn(st.LABELS_UNAVAILABLE_WARNING, result["warnings"])

    def test_dry_run_is_503(self):
        with mock.patch.object(self.rc, "update_received") as write, \
             self.assertLogs(self.client.application.logger, level="ERROR"):
            resp = self.client.post("/closeout/label", json=self.body(dry_run=True))
        self.assertEqual(resp.status_code, 503)
        write.assert_not_called()

    def test_confirm_is_503_and_procore_untouched(self):
        with mock.patch.object(self.rc, "update_received") as write, \
             self.assertLogs(self.client.application.logger, level="ERROR"):
            resp = self.client.post("/closeout/label", json=self.body(confirm=True))
        self.assertEqual(resp.status_code, 503)
        self.assertIn("Nothing was changed in Procore", resp.get_json()["error"])
        write.assert_not_called()
