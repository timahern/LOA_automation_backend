#Close-out PACKAGE: every close-out file for a project, renamed and filed into
#a zip, plus "Closeout Index.csv". Read-only toward Procore.
#
#Three layers, so a second layout ("by doc type") can be added later without
#touching the rest:
#   1. plan_*      pure: status payload -> where every file goes in the zip.
#                  LAYOUTS maps a layout name to its plan function.
#   2. build_index pure: plan + download results -> the CSV rows.
#   3. build_package  does the work: fetch status, download each file with a
#                  fresh URL, write the zip. Every Procore/storage call goes
#                  through a module-level function, so tests mock them.
#
#Naming fallback per file: saved label -> confident filename guess -> the
#original filename (and then it goes in <folder>/_Unsorted/).

import csv
import io
import logging
import os
import re
import threading
import zipfile
from concurrent.futures import ThreadPoolExecutor

import requests

from closeout import config
from closeout import status as st
from closeout.procore_fetch import CloseoutFetchError, find_file, get_item, get_project

logger = logging.getLogger(__name__)

INDEX_NAME = "Closeout Index.csv"
UNSORTED = "_Unsorted"
DOWNLOAD_WORKERS = 4                 #parallel file downloads (t3.micro: keep it small)
MAX_STEM = 120                       #filename length cap (Windows paths max out at 260)
MAX_FOLDER = 80

#in COMBINED names only ("Jersey Tile - Warranty + DGC FLW.pdf"); a file with
#one doc type uses the full label
SHORT_DOC_NAMES = {
    "DGC Final Lien Waiver": "DGC FLW",
    "Client Final Lien Waiver": "Client FLW",
    "Third Party Certificate of Compliance": "3rd Party CoC",
    "Building Department Signoff": "Bldg Dept Signoff",
    "Proof of OCIP Closeout": "OCIP Closeout",
    "As Built Drawings": "As-Builts",
}

STATUS_TEXT = {
    st.RECEIVED: "received",
    st.LIKELY_RECEIVED: "likely received",
    st.MISSING: "missing",
    st.UNKNOWN: "unknown",
}

INDEX_COLUMNS = ["Sub", "Trade", "Item", "Doc type", "Status", "File in zip", "Source", "Original file name"]


# ── names ──────────────────────────────────────────────────────────────────

_RESERVED = {"CON", "PRN", "AUX", "NUL"} | {f"COM{i}" for i in range(1, 10)} | {f"LPT{i}" for i in range(1, 10)}


def sanitize(name, max_len=MAX_STEM):

    #one path component that Windows will accept: no <>:"/\|?* or control
    #chars, no trailing dot/space, not a reserved device name, not empty

    name = str(name or "")
    name = re.sub(r'[/\\|:]', "-", name)
    name = re.sub(r"\s+", " ", name)               #tabs/newlines -> spaces first
    name = re.sub(r'[<>"?*\x00-\x1f]', "", name).strip()
    name = name[:max_len].rstrip(" .")
    if not name:
        return "_"
    if name.split(".")[0].upper() in _RESERVED:
        name = name + "_"
    return name


def split_title(title):
    #"K-Tech Mechanical - Sprinkler" -> ("K-Tech Mechanical", "Sprinkler"); no " - " -> (title, "")
    title = (title or "").strip()
    if " - " in title:
        sub, trade = title.split(" - ", 1)
        return sub.strip(), trade.strip()
    return title, ""


def sub_and_trade(row):
    #from the item title; falls back to the first assignee's company, then the item number
    sub, trade = split_title(row.get("subject"))
    if not sub:
        companies = [a.get("company") for a in row.get("assignees") or [] if a.get("company")]
        sub = companies[0] if companies else (row.get("number") or f"Item {row.get('id')}")
    return sub, trade


def doc_part(doc_types):
    if len(doc_types) == 1:
        return doc_types[0]
    return " + ".join(SHORT_DOC_NAMES.get(d, d) for d in doc_types)


def file_ext(filename):
    return os.path.splitext(filename or "")[1].lower()


def named_file(sub, doc_types, original):
    #"<Sub> - <Doc type(s)><ext>", or the original filename when there are no doc types
    ext = file_ext(original)
    if not doc_types:
        stem, ext = os.path.splitext(original or "file")
        return sanitize(stem) + sanitize(ext.lower(), 10) if ext else sanitize(stem)
    stem = sanitize(f"{sub} - {doc_part(doc_types)}", MAX_STEM)
    return stem + (sanitize(ext, 10) if ext else "")


class NameRegistry:

    #hands out unique names per folder, case-insensitively (Windows treats
    #"A.pdf" and "a.pdf" as the same file): "x.pdf", "x (2).pdf", "x (3).pdf"

    def __init__(self):
        self._used = {}

    def claim(self, folder, name):
        used = self._used.setdefault(folder.lower(), set())
        stem, ext = os.path.splitext(name)
        candidate, n = name, 1
        while candidate.lower() in used:
            n += 1
            candidate = f"{stem} ({n}){ext}"
        used.add(candidate.lower())
        return candidate


# ── layouts ────────────────────────────────────────────────────────────────
#
#A plan is {"root", "entries"}: one entry per (item, file) — each file is
#downloaded ONCE — with
#   zip_paths      every path the file is written to (a combined file can go
#                  into several doc-type folders)
#   paths_by_doc   {doc type: the path that holds it}, for the index
#   unsorted       True if it went to _Unsorted (no label, no confident guess)

def _file_source(f):
    if f.get("labeled"):
        return "labeled"
    if f.get("guessed_type"):
        return "guessed"
    return "none"


def _entry(row, f, sub, trade, source, doc_types, original, paths_by_doc, zip_paths):
    return {
        "row_id": row["id"],
        "item_id": row["id"],
        "file_id": f.get("id"),
        "sub": sub,
        "trade": trade,
        "item_number": row.get("number"),
        "original": original,
        "doc_types": doc_types,
        "source": source,
        "unsorted": source == "none",
        "paths_by_doc": paths_by_doc,
        "zip_paths": zip_paths,
    }


def _files_of(row):
    #(file, source, doc_types, original) for each file on the row. labeled ->
    #its label (several types, or [] = "none of these"); guessed -> the one
    #confident guess; otherwise no doc types
    for f in row.get("files") or []:
        source = _file_source(f)
        doc_types = list(f.get("doc_types") or []) if source != "none" else []
        yield f, source, doc_types, f.get("label") or f"file-{f.get('id')}"


def plan_by_sub(status, root):

    #<root>/<Sub - Trade>/<Sub - Doc type>.pdf; unclassified files in
    #<Sub - Trade>/_Unsorted/ under their original names.

    names = NameRegistry()
    names.claim(root, INDEX_NAME)
    entries = []
    for row in status["rows"]:
        sub, trade = sub_and_trade(row)
        folder_name = sanitize(row.get("subject") or (f"{sub} - {trade}" if trade else sub), MAX_FOLDER)
        folder = f"{root}/{names.claim(root, folder_name)}"
        for f, source, doc_types, original in _files_of(row):
            target_dir = f"{folder}/{UNSORTED}" if source == "none" else folder
            path = f"{target_dir}/{names.claim(target_dir, named_file(sub, doc_types, original))}"
            entries.append(_entry(row, f, sub, trade, source, doc_types, original,
                                  {d: path for d in doc_types}, [path]))
    return {"root": root, "entries": entries}


OTHER = "_Other"     #by_doc_type: files a human labeled "none of these"


def doc_type_names(doc_type):
    #(folder, words-in-file-name) for a Procore doc type label, from config
    names = config.PACKAGE_DOC_TYPES.get(doc_type) or {}
    return sanitize(names.get("folder") or doc_type, MAX_FOLDER), names.get("file") or doc_type


def display_subs(rows):

    #{row id: name used in file names}. The sub is the title before " - ";
    #only when one sub has several items is the trade added, so they don't
    #collide: "Jersey Tile (Ceramic Tile)". No trade -> the item number.

    subs = {r["id"]: sub_and_trade(r) for r in rows}
    counts = {}
    for sub, _ in subs.values():
        counts[sub.lower()] = counts.get(sub.lower(), 0) + 1
    out = {}
    for r in rows:
        sub, trade = subs[r["id"]]
        if counts[sub.lower()] > 1:
            sub = f"{sub} ({trade or r.get('number') or r['id']})"
        out[r["id"]] = sub
    return out


def plan_by_doc_type(status, root):

    #<root>/<doc type folder>/<Sub> <Doc type>.pdf — one folder per doc type
    #(names in config.PACKAGE_DOC_TYPES). A combined file goes into EACH of its
    #types' folders, named for that folder's type. Unclassified files:
    #_Unsorted/<Sub> - <original filename>; labeled "none of these": _Other/ (same naming).

    names = NameRegistry()
    names.claim(root, INDEX_NAME)
    display = display_subs(status["rows"])
    entries = []
    for row in status["rows"]:
        sub, trade = sub_and_trade(row)
        who = display[row["id"]]
        for f, source, doc_types, original in _files_of(row):
            paths_by_doc, zip_paths = {}, []
            if doc_types:
                ext = file_ext(original)
                for doc in doc_types:
                    folder, words = doc_type_names(doc)
                    target_dir = f"{root}/{folder}"
                    name = sanitize(f"{who} {words}") + (sanitize(ext, 10) if ext else "")
                    path = f"{target_dir}/{names.claim(target_dir, name)}"
                    paths_by_doc[doc] = path
                    zip_paths.append(path)
            else:
                target_dir = f"{root}/{UNSORTED if source == 'none' else OTHER}"
                stem, ext = os.path.splitext(original)
                name = sanitize(f"{who} - {stem}") + (sanitize(ext.lower(), 10) if ext else "")
                zip_paths.append(f"{target_dir}/{names.claim(target_dir, name)}")
            entries.append(_entry(row, f, sub, trade, source, doc_types, original, paths_by_doc, zip_paths))
    return {"root": root, "entries": entries}


DEFAULT_LAYOUT = "by_doc_type"
#by_sub is kept (and reachable via the API's "layout") but not offered in the UI
LAYOUTS = {"by_doc_type": plan_by_doc_type, "by_sub": plan_by_sub}


# ── index ──────────────────────────────────────────────────────────────────

def _cell(value):
    #a spreadsheet must not run a sub's filename as a formula
    value = "" if value is None else str(value)
    return "'" + value if value[:1] in ("=", "+", "-", "@", "\t", "\r") else value


def _in_root(path, root):
    return path[len(root) + 1:] if path.startswith(root + "/") else path


def _paths(e, root):
    return "; ".join(_in_root(p, root) for p in e["zip_paths"])


def build_index(status, plan, failed_ids):

    #CSV rows (lists, header first). failed_ids = {(item_id, file_id)} that
    #couldn't be downloaded. Every file in the zip appears at least once.

    root = plan["root"]
    by_row = {}
    for e in plan["entries"]:
        by_row.setdefault(e["row_id"], []).append(e)
    ok = lambda e: (e["item_id"], e["file_id"]) not in failed_ids

    out = [INDEX_COLUMNS]
    for row in status["rows"]:
        sub, trade = sub_and_trade(row)
        entries = by_row.get(row["id"], [])
        covered = set()
        for doc in row.get("required") or []:
            doc_status = row["docs"].get(doc)
            if doc_status is None:          #ignored doc type (e.g. Attic Stock)
                continue
            covering = [e for e in entries if doc in e["doc_types"] and ok(e)]
            covered.update(id(e) for e in covering)
            source = ("labeled" if any(e["source"] == "labeled" for e in covering)
                      else "guessed" if covering else "none")
            out.append([sub, trade, row.get("number"), doc, STATUS_TEXT.get(doc_status, doc_status),
                        "; ".join(_in_root(e["paths_by_doc"][doc], root) for e in covering), source,
                        "; ".join(e["original"] for e in covering)])
        for e in entries:
            if not ok(e):
                out.append([sub, trade, row.get("number"), "; ".join(e["doc_types"]), "couldn't download",
                            "", e["source"], e["original"]])
            elif e["unsorted"]:
                out.append([sub, trade, row.get("number"), "", "unclassified",
                            _paths(e, root), "none", e["original"]])
            elif id(e) not in covered:
                #downloaded and named, but covers no required doc: labeled
                #"none of these", or a doc type this item doesn't require
                out.append([sub, trade, row.get("number"), "; ".join(e["doc_types"]),
                            "not required" if e["doc_types"] else "not a close-out doc",
                            _paths(e, root), e["source"], e["original"]])
    return [[_cell(c) for c in r] for r in out]


def index_csv_bytes(rows):
    buf = io.StringIO()
    csv.writer(buf, lineterminator="\r\n").writerows(rows)
    return buf.getvalue().encode("utf-8-sig")       #BOM: Excel opens it as UTF-8


# ── summary (no downloads) ─────────────────────────────────────────────────

def summarize(status):
    subs, totals = [], {"files": 0, "labeled": 0, "guessed": 0, "unclassified": 0, "missing": 0}
    for row in status["rows"]:
        sub, trade = sub_and_trade(row)
        files = row.get("files") or []
        s = {
            "item_id": row["id"],
            "number": row.get("number"),
            "sub": sub,
            "trade": trade,
            "files": len(files),
            "labeled": sum(_file_source(f) == "labeled" for f in files),
            "guessed": sum(_file_source(f) == "guessed" for f in files),
            "unclassified": sum(_file_source(f) == "none" for f in files),
            "missing": [d for d, v in row["docs"].items() if v == st.MISSING],
        }
        subs.append(s)
        for k in ("files", "labeled", "guessed", "unclassified"):
            totals[k] += s[k]
        totals["missing"] += len(s["missing"])
    return {"totals": totals, "subs": subs}


# ── the work ───────────────────────────────────────────────────────────────

class DownloadFailed(Exception):
    pass


def download_to(url, dest):
    #stream one file from a signed link to disk. no auth header: the signature
    #is the auth, and our bearer token must never go to storage/S3
    try:
        with requests.get(url, stream=True, timeout=(10, 120)) as r:
            if r.status_code != 200:
                raise DownloadFailed(f"storage HTTP {r.status_code}")
            with open(dest, "wb") as fh:
                for chunk in r.iter_content(chunk_size=1024 * 1024):
                    if chunk:
                        fh.write(chunk)
    except requests.RequestException as e:
        raise DownloadFailed(type(e).__name__) from e


def project_root_name(company_id, project_id, tokens=None):
    try:
        p = get_project(company_id, project_id, tokens=tokens)
        label = p.get("number") or p.get("name")
    except PermissionError:
        raise
    except Exception:
        logger.exception("close-out package: couldn't read project %s; using its id", project_id)
        label = None
    return sanitize(f"{label or f'Project {project_id}'} Close-Out", MAX_FOLDER)


def build_package(company_id, project_id, work_dir, tokens=None, layout=DEFAULT_LAYOUT,
                  status=None, progress=None):

    #downloads every file and writes <work_dir>/<root>.zip. One file failing
    #never fails the zip: it's skipped, logged and listed in the index.
    #Returns {"zip_path", "filename", "total", "failed": [...]}.
    #`progress(done, failed, total)` is called as files finish.

    if status is None:
        status = st.get_closeout_status(project_id, company_id=company_id, tokens=tokens)
    root = project_root_name(company_id, project_id, tokens)
    plan = LAYOUTS[layout](status, root)
    entries = plan["entries"]
    total = len(entries)

    parts_dir = os.path.join(work_dir, "parts")
    os.makedirs(parts_dir, exist_ok=True)
    zip_name = root + ".zip"
    zip_path = os.path.join(work_dir, zip_name)

    zip_lock, count_lock = threading.Lock(), threading.Lock()
    failed, done = [], [0]

    def report():
        if progress:
            progress(done[0], len(failed), total)

    def fail(e, reason):
        logger.warning("close-out package: couldn't download file %s on item %s (project %s): %s",
                       e["file_id"], e["item_id"], project_id, reason)
        with count_lock:
            failed.append({"item_id": e["item_id"], "file_id": e["file_id"], "original": e["original"],
                           "reason": reason})
            report()

    def fresh_url(e):
        #re-read the item right before downloading: procore's links expire fast
        item = get_item(company_id, project_id, e["item_id"], tokens=tokens)
        f = find_file(item, e["file_id"]) if item is not None else None
        if not f or not f.get("url"):
            raise DownloadFailed("file is no longer on the item")
        return f["url"]

    def one(e, zf):
        part = os.path.join(parts_dir, f"{e['item_id']}_{e['file_id']}")
        try:
            try:
                download_to(fresh_url(e), part)
            except DownloadFailed as first:
                if "no longer" in str(first):
                    raise
                download_to(fresh_url(e), part)     #one retry with a brand-new link
            with zip_lock:
                for path in e["zip_paths"]:          #a combined file lands in each of its folders
                    zf.write(part, path)
            with count_lock:
                done[0] += 1
                report()
        except PermissionError:
            raise                                    #signed out: the whole job stops
        except (DownloadFailed, CloseoutFetchError, OSError) as ex:
            fail(e, str(ex))
        except Exception as ex:                       #never let one file sink the zip
            logger.exception("close-out package: unexpected error on file %s", e["file_id"])
            fail(e, type(ex).__name__)
        finally:
            if os.path.exists(part):
                os.remove(part)

    report()
    #PDFs barely compress; STORED keeps the micro's CPU free
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as zf:
        with ThreadPoolExecutor(max_workers=DOWNLOAD_WORKERS) as pool:
            for fut in [pool.submit(one, e, zf) for e in entries]:
                fut.result()                         #re-raises PermissionError
        failed_ids = {(f["item_id"], f["file_id"]) for f in failed}
        zf.writestr(f"{root}/{INDEX_NAME}", index_csv_bytes(build_index(status, plan, failed_ids)))

    return {"zip_path": zip_path, "filename": zip_name, "total": total, "failed": failed}
