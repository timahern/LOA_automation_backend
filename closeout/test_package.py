#Offline tests for the close-out package download — no Procore, no network.
#
#   python -m unittest closeout.test_package -v
#
#Status comes from the Wythe fixture (closeout/fixtures/3112630_items.json)
#through the real build_status; every file download is mocked.

import csv
import io
import os
import tempfile
import time
import unittest
import zipfile
from unittest import mock

from flask import Flask

#importing test_closeout points labels.DB_PATH at a throwaway file first
from closeout.test_closeout import load_fixture, CO3_FILE
from closeout import status as st
from closeout import package as pk
from closeout import download_jobs as dj

ROOT = "25-020-G Close-Out"


def status_with(labels=None):
    fx = load_fixture()
    return st.build_status(fx["items"], fx["doc_types"], labels or {})


def label(*doc_types):
    return {"doc_types": list(doc_types), "labeled_by": "Tim", "labeled_at": "2026-11-30T00:00:00Z"}


def paths(plan):
    return [p for e in plan["entries"] for p in e["zip_paths"]]


def entry(plan, original, item_number=None):
    return next(e for e in plan["entries"] if e["original"] == original
                and (item_number is None or e["item_number"] == item_number))


class Sanitize(unittest.TestCase):

    def test_windows_illegal_chars(self):
        self.assertEqual(pk.sanitize('A/B\\C:D|E<F>G"H?I*J'), "A-B-C-D-EFGHIJ")

    def test_trailing_dots_spaces_and_whitespace(self):
        self.assertEqual(pk.sanitize("  Sub   Name . . "), "Sub Name")
        self.assertEqual(pk.sanitize("tab\tand\nnewline"), "tab and newline")

    def test_reserved_device_names(self):
        for name, want in (("CON", "CON_"), ("con", "con_"), ("NUL.pdf", "NUL.pdf_"), ("COM1", "COM1_"),
                           ("lpt9", "lpt9_")):
            self.assertEqual(pk.sanitize(name), want)
        self.assertEqual(pk.sanitize("Console"), "Console")

    def test_empty_and_long(self):
        self.assertEqual(pk.sanitize(""), "_")
        self.assertEqual(pk.sanitize("???"), "_")
        self.assertEqual(len(pk.sanitize("x" * 500)), pk.MAX_STEM)

    def test_split_title(self):
        self.assertEqual(pk.split_title("K-Tech Mechanical - Sprinkler"), ("K-Tech Mechanical", "Sprinkler"))
        self.assertEqual(pk.split_title("Jersey Tile - Polished Concrete"), ("Jersey Tile", "Polished Concrete"))
        self.assertEqual(pk.split_title("NY Painters"), ("NY Painters", ""))
        self.assertEqual(pk.split_title("A - B - C"), ("A", "B - C"))

    def test_sub_falls_back_to_assignee_company_then_number(self):
        self.assertEqual(pk.sub_and_trade({"subject": "", "assignees": [{"company": "ACME LLC"}]}), ("ACME LLC", ""))
        self.assertEqual(pk.sub_and_trade({"subject": "", "assignees": [], "number": "Close Out-4"}),
                         ("Close Out-4", ""))


class BySubLayout(unittest.TestCase):
    #the original layout: kept in LAYOUTS, not offered in the UI

    def test_guessed_file_is_renamed(self):
        plan = pk.plan_by_sub(status_with(), ROOT)
        e = entry(plan, "25-020-G - Cleaning - FLW.pdf")
        self.assertEqual(e["zip_paths"][0],
                         f"{ROOT}/Great Cleaning Contractors/Great Cleaning Contractors - DGC Final Lien Waiver.pdf")
        self.assertEqual(e["source"], "guessed")

    def test_folder_is_sub_dash_trade(self):
        e = entry(pk.plan_by_sub(status_with(), ROOT), "WC Finisher - FLW.pdf")
        self.assertEqual(e["zip_paths"][0], f"{ROOT}/WC Finisher - Taping/WC Finisher - DGC Final Lien Waiver.pdf")

    def test_unclassified_keeps_name_in_unsorted(self):
        e = entry(pk.plan_by_sub(status_with(), ROOT), "Report_016555.pdf", "Close Out-3")
        self.assertEqual(e["zip_paths"][0], f"{ROOT}/Jersey Tile - Ceramic Tile/_Unsorted/Report_016555.pdf")
        self.assertEqual((e["source"], e["doc_types"]), ("none", []))

    def test_saved_label_beats_guess(self):
        #the Cleaning FLW file guesses as DGC FLW; a label saying Warranty wins
        fx_file = entry(pk.plan_by_sub(status_with(), ROOT), "25-020-G - Cleaning - FLW.pdf")["file_id"]
        plan = pk.plan_by_sub(status_with({str(fx_file): label("Warranty")}), ROOT)
        e = entry(plan, "25-020-G - Cleaning - FLW.pdf")
        self.assertEqual(e["zip_paths"][0], f"{ROOT}/Great Cleaning Contractors/Great Cleaning Contractors - Warranty.pdf")
        self.assertEqual(e["source"], "labeled")

    def test_combined_label_uses_short_names(self):
        plan = pk.plan_by_sub(status_with({str(CO3_FILE): label("Warranty", "DGC Final Lien Waiver")}), ROOT)
        e = entry(plan, "Report_016555.pdf", "Close Out-3")
        self.assertEqual(e["zip_paths"][0], f"{ROOT}/Jersey Tile - Ceramic Tile/Jersey Tile - Warranty + DGC FLW.pdf")

    def test_label_none_of_these_keeps_original_name_outside_unsorted(self):
        plan = pk.plan_by_sub(status_with({str(CO3_FILE): label()}), ROOT)
        e = entry(plan, "Report_016555.pdf", "Close Out-3")
        self.assertEqual(e["zip_paths"][0], f"{ROOT}/Jersey Tile - Ceramic Tile/Report_016555.pdf")

    def test_extension_is_kept_and_lowercased(self):
        self.assertEqual(pk.named_file("Sub", ["Warranty"], "scan.PDF"), "Sub - Warranty.pdf")
        self.assertEqual(pk.named_file("Sub", ["Warranty"], "photo.jpg"), "Sub - Warranty.jpg")
        self.assertEqual(pk.named_file("Sub", ["Warranty"], "noext"), "Sub - Warranty")

    def test_illegal_chars_in_sub_and_original(self):
        self.assertEqual(pk.named_file("A/B: Co", ["Warranty"], "x.pdf"), "A-B- Co - Warranty.pdf")
        self.assertEqual(pk.named_file("Sub", [], 'what?.pdf'), "what.pdf")


class ByDocTypeLayout(unittest.TestCase):

    def plan(self, labels=None, status=None):
        return pk.plan_by_doc_type(status or status_with(labels), ROOT)

    def test_folders_come_from_config(self):
        folders = {p.split("/")[1] for p in paths(self.plan())}
        self.assertEqual(folders, {"Lien Waivers - DGC", "Warranties", "As-Builts",
                                   "Building Department Signoffs", "_Unsorted"})
        self.assertEqual(pk.doc_type_names("Client Final Lien Waiver"), ("Lien Waivers - Client", "Client Lien Waiver"))
        self.assertEqual(pk.doc_type_names("O&M Manuals"), ("O&M Manuals", "O&M Manual"))
        self.assertEqual(pk.doc_type_names("Third Party Certificate of Compliance"),
                         ("Third Party Certificates", "Third Party Certificate"))
        self.assertEqual(pk.doc_type_names("Proof of OCIP Closeout"), ("OCIP Closeout", "OCIP Closeout"))

    def test_unknown_doc_type_falls_back_to_its_label(self):
        self.assertEqual(pk.doc_type_names("Roof Inspection"), ("Roof Inspection", "Roof Inspection"))

    def test_config_tweak_takes_effect(self):
        with mock.patch.dict(pk.config.PACKAGE_DOC_TYPES,
                             {"Warranty": {"folder": "Warranty Letters", "file": "Warranty Ltr"}}):
            e = entry(self.plan(), "New York Painters - Warranty Letter.pdf")
        self.assertEqual(e["zip_paths"], [f"{ROOT}/Warranty Letters/NY Painters Warranty Ltr.pdf"])

    def test_sub_doc_type_names(self):
        ps = paths(self.plan())
        for want in ("Warranties/NY Painters Warranty.pdf",
                     "Lien Waivers - DGC/Mikoma DGC Lien Waiver.pdf",
                     "As-Builts/Mikoma As-Built.pdf",
                     "Building Department Signoffs/Mikoma Building Department Signoff.pdf",
                     "Lien Waivers - DGC/WC Finisher DGC Lien Waiver.pdf",
                     "Warranties/K-Tech Warranty.pdf",
                     "Warranties/K-Tech Mechanical Warranty.pdf"):
            self.assertIn(f"{ROOT}/{want}", ps)

    def test_trade_added_only_when_a_sub_has_several_items(self):
        shown = pk.display_subs(status_with()["rows"])
        by_number = {r["number"]: shown[r["id"]] for r in status_with()["rows"]}
        self.assertEqual(by_number["Close Out-1"], "Jersey Tile (Polished Concrete)")
        self.assertEqual(by_number["Close Out-3"], "Jersey Tile (Ceramic Tile)")
        self.assertEqual(by_number["Close Out-7"], "Mikoma")
        self.assertEqual(by_number["Close Out-5"], "NY Painters")

    def test_same_sub_without_trade_uses_item_number(self):
        rows = [{"id": 1, "subject": "Acme", "number": "Close Out-1", "assignees": []},
                {"id": 2, "subject": "acme - Doors", "number": "Close Out-2", "assignees": []}]
        self.assertEqual(pk.display_subs(rows), {1: "Acme (Close Out-1)", 2: "acme (Doors)"})

    def test_labeled_jersey_tile_warranty(self):
        e = entry(self.plan({str(CO3_FILE): label("Warranty")}), "Report_016555.pdf", "Close Out-3")
        self.assertEqual(e["zip_paths"], [f"{ROOT}/Warranties/Jersey Tile (Ceramic Tile) Warranty.pdf"])

    def test_combined_file_goes_into_each_folder(self):
        e = entry(self.plan({str(CO3_FILE): label("Warranty", "DGC Final Lien Waiver", "Client Final Lien Waiver")}),
                  "Report_016555.pdf", "Close Out-3")
        self.assertEqual(e["zip_paths"], [
            f"{ROOT}/Warranties/Jersey Tile (Ceramic Tile) Warranty.pdf",
            f"{ROOT}/Lien Waivers - DGC/Jersey Tile (Ceramic Tile) DGC Lien Waiver.pdf",
            f"{ROOT}/Lien Waivers - Client/Jersey Tile (Ceramic Tile) Client Lien Waiver.pdf",
        ])
        self.assertEqual(e["paths_by_doc"]["Client Final Lien Waiver"], e["zip_paths"][2])

    def test_real_clash_gets_numbered(self):
        ps = paths(self.plan())
        self.assertIn(f"{ROOT}/As-Builts/Mikoma As-Built.pdf", ps)
        self.assertIn(f"{ROOT}/As-Builts/Mikoma As-Built (2).pdf", ps)

    def test_unsorted_is_sub_dash_original(self):
        e = entry(self.plan(), "Report_016555.pdf", "Close Out-1")
        self.assertEqual(e["zip_paths"], [f"{ROOT}/_Unsorted/Jersey Tile (Polished Concrete) - Report_016555.pdf"])
        self.assertTrue(e["unsorted"])

    def test_labeled_none_of_these_goes_to_other(self):
        e = entry(self.plan({str(CO3_FILE): label()}), "Report_016555.pdf", "Close Out-3")
        self.assertEqual(e["zip_paths"], [f"{ROOT}/_Other/Jersey Tile (Ceramic Tile) - Report_016555.pdf"])
        self.assertFalse(e["unsorted"])

    def test_names_are_sanitized(self):
        s = status_with()
        s["rows"][4]["subject"] = 'N/Y: "Painters"? - Paint'
        e = entry(self.plan(status=s), "New York Painters - Warranty Letter.pdf")
        self.assertEqual(e["zip_paths"], [f"{ROOT}/Warranties/N-Y- Painters Warranty.pdf"])

    def test_every_path_unique_case_insensitive(self):
        ps = paths(self.plan({str(CO3_FILE): label("Warranty", "DGC Final Lien Waiver")}))
        self.assertEqual(len(ps), 15)
        self.assertEqual(len(ps), len({p.lower() for p in ps}))


class BySubClashes(unittest.TestCase):

    def test_two_as_builts_get_numbered(self):
        plan = pk.plan_by_sub(status_with(), ROOT)
        mikoma = [p for p in paths(plan) if "/Mikoma - Electric/" in p]
        self.assertIn(f"{ROOT}/Mikoma - Electric/Mikoma - As Built Drawings.pdf", mikoma)
        self.assertIn(f"{ROOT}/Mikoma - Electric/Mikoma - As Built Drawings (2).pdf", mikoma)
        self.assertEqual(len(mikoma), len(set(p.lower() for p in mikoma)))

    def test_case_insensitive_and_third(self):
        names = pk.NameRegistry()
        self.assertEqual(names.claim("d", "A.pdf"), "A.pdf")
        self.assertEqual(names.claim("d", "a.PDF"), "a (2).PDF")
        self.assertEqual(names.claim("d", "A.pdf"), "A (3).pdf")
        self.assertEqual(names.claim("other", "A.pdf"), "A.pdf")

    def test_same_folder_title_twice(self):
        s = status_with()
        s["rows"][1]["subject"] = s["rows"][0]["subject"]
        folders = {p.split("/")[1] for p in paths(pk.plan_by_sub(s, ROOT))}
        self.assertIn("Jersey Tile - Polished Concrete", folders)
        self.assertIn("Jersey Tile - Polished Concrete (2)", folders)

    def test_every_path_unique(self):
        ps = paths(pk.plan_by_sub(status_with(), ROOT))
        self.assertEqual(len(ps), 14)
        self.assertEqual(len(ps), len(set(p.lower() for p in ps)))


class Index(unittest.TestCase):

    def rows(self, labels=None, failed=frozenset()):
        s = status_with(labels)
        plan = pk.plan_by_doc_type(s, ROOT)
        fail_ids = {(entry(plan, o, n)["item_id"], entry(plan, o, n)["file_id"]) for o, n in failed}
        out = pk.build_index(s, plan, fail_ids)
        return out[0], [dict(zip(out[0], r)) for r in out[1:]]

    def find(self, rows, **kw):
        return [r for r in rows if all(r[k] == v for k, v in kw.items())]

    def test_header(self):
        header, _ = self.rows()
        self.assertEqual(header, pk.INDEX_COLUMNS)

    def test_missing_doc_row(self):
        _, rows = self.rows()
        r = self.find(rows, Item="Close Out-8", **{"Doc type": "Building Department Signoff"})
        self.assertEqual(len(r), 1)
        self.assertEqual((r[0]["Status"], r[0]["File in zip"], r[0]["Source"]), ("missing", "", "none"))
        self.assertEqual((r[0]["Sub"], r[0]["Trade"]), ("K-Tech Mechanical", "Sprinkler"))

    def test_received_doc_lists_its_file(self):
        _, rows = self.rows()
        r = self.find(rows, Item="Close Out-4", **{"Doc type": "DGC Final Lien Waiver"})[0]
        self.assertEqual(r["Status"], "received")
        self.assertEqual(r["File in zip"], "Lien Waivers - DGC/Great Cleaning Contractors DGC Lien Waiver.pdf")
        self.assertEqual(r["Source"], "guessed")

    def test_one_row_per_required_doc(self):
        s = status_with()
        _, rows = self.rows()
        required = sum(len([d for d in r["required"] if d in r["docs"]]) for r in s["rows"])
        doc_rows = [r for r in rows if r["Status"] in ("received", "likely received", "missing", "unknown")]
        self.assertEqual(len(doc_rows), required)

    def test_unclassified_file_row(self):
        _, rows = self.rows()
        r = self.find(rows, Item="Close Out-3", Status="unclassified")
        self.assertEqual(len(r), 1)
        self.assertEqual(r[0]["File in zip"], "_Unsorted/Jersey Tile (Ceramic Tile) - Report_016555.pdf")
        self.assertEqual(r[0]["Original file name"], "Report_016555.pdf")

    def test_labeled_combined_covers_both_docs(self):
        _, rows = self.rows({str(CO3_FILE): label("Warranty", "DGC Final Lien Waiver")})
        want = {"Warranty": "Warranties/Jersey Tile (Ceramic Tile) Warranty.pdf",
                "DGC Final Lien Waiver": "Lien Waivers - DGC/Jersey Tile (Ceramic Tile) DGC Lien Waiver.pdf"}
        for doc, path in want.items():
            r = self.find(rows, Item="Close Out-3", **{"Doc type": doc})[0]
            self.assertEqual(r["File in zip"], path)           #each doc row points at ITS folder's copy
            self.assertEqual(r["Source"], "labeled")
        self.assertEqual(self.find(rows, Item="Close Out-3", Status="unclassified"), [])

    def test_failed_download_row_and_doc_row_loses_file(self):
        _, rows = self.rows(failed={("25-020-G - Cleaning - FLW.pdf", None)})
        failed = self.find(rows, Status="couldn't download")
        self.assertEqual(len(failed), 1)
        self.assertEqual((failed[0]["Item"], failed[0]["Doc type"], failed[0]["File in zip"]),
                         ("Close Out-4", "DGC Final Lien Waiver", ""))
        self.assertEqual(failed[0]["Original file name"], "25-020-G - Cleaning - FLW.pdf")
        doc = self.find(rows, Item="Close Out-4", **{"Doc type": "DGC Final Lien Waiver"})[0]
        self.assertEqual((doc["File in zip"], doc["Source"]), ("", "none"))

    def test_every_downloaded_file_is_in_the_index(self):
        s = status_with({str(CO3_FILE): label("Warranty", "DGC Final Lien Waiver")})
        plan = pk.plan_by_doc_type(s, ROOT)
        out = pk.build_index(s, plan, set())
        listed = {p for r in out[1:] for p in r[5].split("; ") if p}
        self.assertEqual(listed, {p[len(ROOT) + 1:] for p in paths(plan)})

    def test_formula_cells_are_neutralized(self):
        self.assertEqual(pk._cell("=HYPERLINK(1)"), "'=HYPERLINK(1)")
        self.assertEqual(pk._cell("Warranty"), "Warranty")

    def test_csv_has_bom_and_crlf(self):
        b = pk.index_csv_bytes([["a", "b"], ["1", "2"]])
        self.assertTrue(b.startswith(b"\xef\xbb\xbf"))
        self.assertIn(b"\r\n", b)


class Summary(unittest.TestCase):

    def test_counts(self):
        s = pk.summarize(status_with())
        self.assertEqual(s["totals"], {"files": 14, "labeled": 0, "guessed": 11, "unclassified": 3, "missing": 3})
        k = next(x for x in s["subs"] if x["number"] == "Close Out-8")
        self.assertEqual((k["sub"], k["trade"]), ("K-Tech Mechanical", "Sprinkler"))
        self.assertEqual(sorted(k["missing"]), ["As Built Drawings", "Building Department Signoff"])

    def test_labels_move_counts(self):
        s = pk.summarize(status_with({str(CO3_FILE): label("Warranty")}))
        self.assertEqual((s["totals"]["labeled"], s["totals"]["unclassified"], s["totals"]["missing"]), (1, 2, 2))


def fake_item(item_id, project_id=None, company_id=None):
    #the fixture item, with a fake signed URL per file
    for i in load_fixture()["items"]:
        if i["id"] == item_id:
            for f in i["custom_fields"]["custom_field_294897"]["value"]:
                f["url"] = f"https://storage.example/{f['id']}?sig=fresh"
            return i
    return None


class BuildPackage(unittest.TestCase):

    def setUp(self):
        self.work = tempfile.mkdtemp(prefix="closeout_test_pkg_")
        self.status = status_with()
        self.calls = []
        self.patches = [
            mock.patch.object(pk, "get_project", return_value={"id": 3112630, "name": "Wythe", "number": "25-020-G"}),
            mock.patch.object(pk, "get_item", side_effect=lambda c, p, i, tokens=None: (self.calls.append(i), fake_item(i))[1]),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()

    def run_build(self, download):
        with mock.patch.object(pk, "download_to", side_effect=download):
            return pk.build_package("71927", 3112630, self.work, status=self.status)

    @staticmethod
    def ok_download(url, dest):
        with open(dest, "wb") as fh:
            fh.write(b"%PDF " + url.encode())

    def test_zip_has_every_file_and_the_index(self):
        result = self.run_build(self.ok_download)
        self.assertEqual((result["total"], result["failed"]), (14, []))
        self.assertEqual(result["filename"], "25-020-G Close-Out.zip")
        with zipfile.ZipFile(result["zip_path"]) as zf:
            names = zf.namelist()
            self.assertIn(f"{ROOT}/{pk.INDEX_NAME}", names)
            self.assertEqual(len(names), 15)
            self.assertTrue(all(n.startswith(ROOT + "/") for n in names))
            self.assertTrue(all(i.compress_type == zipfile.ZIP_STORED for i in zf.infolist()))
            body = zf.read(f"{ROOT}/Lien Waivers - DGC/Great Cleaning Contractors DGC Lien Waiver.pdf")
            self.assertTrue(body.startswith(b"%PDF https://storage.example/"))

    def test_combined_file_downloaded_once_written_to_each_folder(self):
        self.status = status_with({str(CO3_FILE): label("Warranty", "DGC Final Lien Waiver")})
        urls = []
        def download(url, dest):
            urls.append(url)
            self.ok_download(url, dest)
        result = self.run_build(download)
        self.assertEqual(len(urls), 14)                            #one download per file
        with zipfile.ZipFile(result["zip_path"]) as zf:
            a = zf.read(f"{ROOT}/Warranties/Jersey Tile (Ceramic Tile) Warranty.pdf")
            b = zf.read(f"{ROOT}/Lien Waivers - DGC/Jersey Tile (Ceramic Tile) DGC Lien Waiver.pdf")
            self.assertEqual(len(zf.namelist()), 16)               #15 paths + index
        self.assertEqual(a, b)

    def test_by_sub_layout_still_builds(self):
        with mock.patch.object(pk, "download_to", side_effect=self.ok_download):
            result = pk.build_package("71927", 3112630, self.work, status=self.status, layout="by_sub")
        with zipfile.ZipFile(result["zip_path"]) as zf:
            self.assertIn(f"{ROOT}/Mikoma - Electric/Mikoma - Warranty.pdf", zf.namelist())

    def test_fresh_item_read_per_file(self):
        self.run_build(self.ok_download)
        self.assertEqual(len(self.calls), 14)

    def test_one_failure_is_skipped_logged_and_indexed(self):
        def download(url, dest):
            if "Report" in url or url.endswith(str(CO3_FILE) + "?sig=fresh"):
                raise pk.DownloadFailed("storage HTTP 500")
            self.ok_download(url, dest)
        with self.assertLogs("closeout.package", level="WARNING"):
            result = self.run_build(download)
        self.assertEqual(len(result["failed"]), 1)
        self.assertEqual(result["failed"][0]["original"], "Report_016555.pdf")
        with zipfile.ZipFile(result["zip_path"]) as zf:
            self.assertEqual(len(zf.namelist()), 14)                #13 files + index
            index = list(csv.DictReader(io.StringIO(zf.read(f"{ROOT}/{pk.INDEX_NAME}").decode("utf-8-sig"))))
        bad = [r for r in index if r["Status"] == "couldn't download"]
        self.assertEqual([(r["Item"], r["Original file name"]) for r in bad], [("Close Out-3", "Report_016555.pdf")])

    def test_retries_once_with_a_new_link(self):
        attempts = []
        def download(url, dest):
            attempts.append(url)
            if len(attempts) == 1:
                raise pk.DownloadFailed("storage HTTP 403")
            self.ok_download(url, dest)
        result = self.run_build(download)
        self.assertEqual(result["failed"], [])
        self.assertEqual(len(self.calls), 15)                      #one extra item read for the retry

    def test_file_gone_from_item_is_a_failure_not_a_crash(self):
        gone = self.status["rows"][3]["files"][0]["id"]
        def item_without(c, p, i, tokens=None):
            item = fake_item(i)
            vals = item["custom_fields"]["custom_field_294897"]["value"]
            item["custom_fields"]["custom_field_294897"]["value"] = [f for f in vals if f["id"] != gone]
            return item
        with mock.patch.object(pk, "get_item", side_effect=item_without), self.assertLogs("closeout.package", "WARNING"):
            result = self.run_build(self.ok_download)
        self.assertEqual([f["reason"] for f in result["failed"]], ["file is no longer on the item"])

    def test_unexpected_error_on_one_file_does_not_sink_the_zip(self):
        def download(url, dest):
            if url.endswith(str(CO3_FILE) + "?sig=fresh"):
                raise ValueError("boom")
            self.ok_download(url, dest)
        with self.assertLogs("closeout.package", "WARNING"):
            result = self.run_build(download)
        self.assertEqual(len(result["failed"]), 1)

    def test_signed_out_stops_the_build(self):
        def download(url, dest):
            raise PermissionError("Not signed in")
        with self.assertRaises(PermissionError):
            self.run_build(download)

    def test_parts_are_removed(self):
        self.run_build(self.ok_download)
        self.assertEqual(os.listdir(os.path.join(self.work, "parts")), [])

    def test_project_lookup_failure_falls_back_to_id(self):
        with mock.patch.object(pk, "get_project", side_effect=pk.CloseoutFetchError("HTTP 500")), \
             self.assertLogs("closeout.package", "ERROR"):
            self.assertEqual(pk.project_root_name("71927", 42), "Project 42 Close-Out")


class Jobs(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="closeout_test_tmproot_")
        self.p_root = mock.patch.object(dj, "_tmp_root", return_value=self.tmp)
        self.p_root.start()
        dj._JOBS.clear()

    def tearDown(self):
        self.p_root.stop()
        dj._JOBS.clear()

    def wait(self, job_id):
        dj._JOBS[job_id]["thread"].join(10)

    def test_success_then_finish_removes_temp_dir(self):
        def build(company_id, project_id, work_dir, tokens=None, layout=None, progress=None):
            path = os.path.join(work_dir, "x.zip")
            with zipfile.ZipFile(path, "w") as zf:
                zf.writestr("a", "b")
            progress(1, 0, 1)
            return {"zip_path": path, "filename": "x.zip", "total": 1, "failed": []}
        with mock.patch.object(dj.package, "build_package", side_effect=build):
            job = dj.start_job("71927", 1, tokens=None)
            self.wait(job)
        status = dj.job_status(job)
        self.assertEqual((status["state"], status["done"], status["total"], status["filename"]), ("done", 1, 1, "x.zip"))
        path, name = dj.job_zip(job)
        work_dir = os.path.dirname(path)
        self.assertTrue(work_dir.startswith(self.tmp))
        self.assertTrue(os.path.basename(work_dir).startswith(dj.TMP_PREFIX))
        dj.finish(job)
        self.assertFalse(os.path.exists(work_dir))
        self.assertIsNone(dj.job_status(job))

    def test_error_cleans_up(self):
        with mock.patch.object(dj.package, "build_package", side_effect=RuntimeError("boom")), \
             self.assertLogs("closeout.download_jobs", "ERROR"):
            job = dj.start_job("71927", 1, tokens=None)
            self.wait(job)
        self.assertEqual(dj.job_status(job)["state"], "error")
        self.assertEqual(dj.job_status(job)["error"], "Building the package failed.")   #no internals
        self.assertFalse(os.path.exists(dj._JOBS[job]["dir"]))
        self.assertIsNone(dj.job_zip(job))

    def test_signed_out_job_says_so(self):
        with mock.patch.object(dj.package, "build_package", side_effect=PermissionError("Not signed in")):
            job = dj.start_job("71927", 1, tokens=None)
            self.wait(job)
        s = dj.job_status(job)
        self.assertEqual((s["state"], s["auth_error"]), ("error", True))
        self.assertFalse(os.path.exists(dj._JOBS[job]["dir"]))

    def test_sweep_removes_only_old_closeout_dirs(self):
        old = tempfile.mkdtemp(prefix=dj.TMP_PREFIX, dir=self.tmp)
        new = tempfile.mkdtemp(prefix=dj.TMP_PREFIX, dir=self.tmp)
        other = tempfile.mkdtemp(prefix="someone_else_", dir=self.tmp)
        past = time.time() - 2 * 3600
        os.utime(old, (past, past))
        os.utime(other, (past, past))
        removed = dj.sweep_stale()
        self.assertEqual(removed, [os.path.basename(old)])
        self.assertTrue(os.path.exists(new) and os.path.exists(other))

    def test_sweep_keeps_running_jobs(self):
        running = tempfile.mkdtemp(prefix=dj.TMP_PREFIX, dir=self.tmp)
        past = time.time() - 2 * 3600
        os.utime(running, (past, past))
        dj._JOBS["x"] = {"state": "running", "created": past, "dir": running}
        self.assertEqual(dj.sweep_stale(), [])
        self.assertTrue(os.path.exists(running))

    def test_too_many_jobs(self):
        dj._JOBS.update({str(i): {"state": "running", "created": time.time(), "dir": "nope"} for i in range(dj.MAX_RUNNING)})
        with self.assertRaises(dj.TooManyJobs):
            dj.start_job("71927", 1, tokens=None)

    def test_status_never_exposes_paths_or_tokens(self):
        dj._JOBS["j"] = {"state": "done", "created": time.time(), "dir": "/secret/dir", "done": 1, "failed": 0,
                         "total": 1, "error": None, "tokens": "TOKEN",
                         "result": {"zip_path": "/secret/dir/x.zip", "filename": "x.zip", "failed": []}}
        text = repr(dj.job_status("j"))
        self.assertNotIn("/secret", text)
        self.assertNotIn("TOKEN", text)


class Routes(unittest.TestCase):

    def setUp(self):
        from routes import closeout as rc
        self.rc = rc
        app = Flask(__name__)
        app.secret_key = "test"
        app.register_blueprint(rc.closeout_bp)
        self.client = app.test_client()
        self.tmp = tempfile.mkdtemp(prefix="closeout_test_tmproot_")
        self.p_root = mock.patch.object(dj, "_tmp_root", return_value=self.tmp)
        self.p_root.start()
        dj._JOBS.clear()

    def tearDown(self):
        self.p_root.stop()
        dj._JOBS.clear()

    def test_summary(self):
        with mock.patch.object(self.rc, "get_closeout_status", return_value=status_with()):
            resp = self.client.post("/closeout/download/summary", json={"project_id": 3112630})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["totals"]["files"], 14)

    def test_summary_needs_project(self):
        self.assertEqual(self.client.post("/closeout/download/summary", json={}).status_code, 400)

    def test_start_needs_sign_in(self):
        with mock.patch.object(self.rc.worker_tokens, "fromSession", side_effect=PermissionError("Not signed in")):
            resp = self.client.post("/closeout/download", json={"project_id": 3112630})
        self.assertEqual(resp.status_code, 401)

    def test_default_layout_is_by_doc_type(self):
        self.assertEqual(pk.DEFAULT_LAYOUT, "by_doc_type")
        self.assertEqual(set(pk.LAYOUTS), {"by_doc_type", "by_sub"})
        with mock.patch.object(self.rc.worker_tokens, "fromSession", return_value=None), \
             mock.patch.object(dj, "start_job", return_value="j") as start:
            self.client.post("/closeout/download", json={"project_id": 1})
            self.client.post("/closeout/download", json={"project_id": 1, "layout": "by_sub"})
        self.assertEqual([c.kwargs["layout"] for c in start.call_args_list], ["by_doc_type", "by_sub"])

    def test_start_rejects_mock_and_bad_layout(self):
        self.assertEqual(self.client.post("/closeout/download", json={"mock": True}).status_code, 400)
        self.assertEqual(self.client.post("/closeout/download",
                                          json={"project_id": 1, "layout": "by_vibes"}).status_code, 400)

    def test_full_flow_and_zip_deleted_after_send(self):
        def build(company_id, project_id, work_dir, tokens=None, layout=None, progress=None):
            path = os.path.join(work_dir, "25-020-G Close-Out.zip")
            with zipfile.ZipFile(path, "w") as zf:
                zf.writestr("25-020-G Close-Out/Closeout Index.csv", "x")
            return {"zip_path": path, "filename": "25-020-G Close-Out.zip", "total": 0, "failed": []}
        with mock.patch.object(self.rc.worker_tokens, "fromSession", return_value=None), \
             mock.patch.object(dj.package, "build_package", side_effect=build):
            resp = self.client.post("/closeout/download", json={"project_id": 3112630})
            self.assertEqual(resp.status_code, 202)
            job = resp.get_json()["job_id"]
            dj._JOBS[job]["thread"].join(10)
        poll = self.client.get(f"/closeout/download/{job}").get_json()
        self.assertEqual(poll["state"], "done")
        work_dir = dj._JOBS[job]["dir"]
        z = self.client.get(f"/closeout/download/{job}/zip")
        self.assertEqual(z.status_code, 200)
        self.assertIn("attachment", z.headers["Content-Disposition"])
        self.assertIn("25-020-G Close-Out.zip", z.headers["Content-Disposition"])
        z.get_data()
        z.close()
        self.assertFalse(os.path.exists(work_dir))
        self.assertEqual(self.client.get(f"/closeout/download/{job}/zip").status_code, 404)

    def test_aborted_download_still_cleans_up(self):
        def build(company_id, project_id, work_dir, tokens=None, layout=None, progress=None):
            path = os.path.join(work_dir, "Zürich Close-Out.zip")
            with open(path, "wb") as fh:
                fh.write(os.urandom(3 * 1024 * 1024))       #several chunks
            return {"zip_path": path, "filename": "Zürich Close-Out.zip", "total": 0, "failed": []}
        with mock.patch.object(self.rc.worker_tokens, "fromSession", return_value=None), \
             mock.patch.object(dj.package, "build_package", side_effect=build):
            job = self.client.post("/closeout/download", json={"project_id": 1}).get_json()["job_id"]
            dj._JOBS[job]["thread"].join(10)
        work_dir = dj._JOBS[job]["dir"]
        z = self.client.get(f"/closeout/download/{job}/zip", buffered=False)
        self.assertIn("filename*=UTF-8''Z%C3%BCrich%20Close-Out.zip", z.headers["Content-Disposition"])
        self.assertIn('filename="Zrich Close-Out.zip"', z.headers["Content-Disposition"])
        next(iter(z.response))                           #first chunk only, then the client goes away
        z.close()
        self.assertFalse(os.path.exists(work_dir))

    def test_unknown_job(self):
        self.assertEqual(self.client.get("/closeout/download/nope").status_code, 404)
        self.assertEqual(self.client.get("/closeout/download/nope/zip").status_code, 404)


class ZipLinkApiKey(unittest.TestCase):

    def test_zip_link_is_exempt_but_poll_and_start_are_not(self):
        import server
        client = server.app.test_client()
        self.assertEqual(client.get("/closeout/download/abc").get_json(), {"error": "Unauthorized"})
        self.assertEqual(client.post("/closeout/download", json={}).get_json(), {"error": "Unauthorized"})
        self.assertEqual(client.post("/closeout/download/summary", json={}).get_json(), {"error": "Unauthorized"})
        self.assertEqual(client.get("/closeout/download/abc/zip").status_code, 404)   #reached the route


if __name__ == "__main__":
    unittest.main()
