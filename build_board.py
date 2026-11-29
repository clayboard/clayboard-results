"""Build the Clayboard results page from submitted export zips.

    py build_board.py --runs runs --verified verified.json --out site

Reads every runs/*.zip, writes site/index.html: one file, inline CSS, no JavaScript, no outside requests.
Python standard library only.

The zips come from strangers, so each one is treated as hostile:
- nothing is ever extracted to disk; only run.json, EXPORT.json and grading/<part>.json are read, in memory;
- a zip is refused (and listed under "Not shown") for too many members (counted before the zip is opened), a
  member or a total that is too large, an unsafe member name, JSON that is over 2 MB or packed like a zip bomb,
  too much JSON in total, bad JSON, a link instead of a file, or a run id or file that is already on the page;
- every value from a zip is HTML-escaped, strings are cut to 80 characters, numbers must be finite.
One bad zip never stops the build.

What a zip cannot do to the ranking:
- a part's score counts only with a non-empty <part>/*.glb and a grading/<part>.json that gives the same score;
- a run gets a position only when every one of its parts counts (a failed part counts 0), so a run cannot drop
  its bad parts by calling them paused, contaminated or ungraded;
- runs are ranked per exam pack (name and fingerprint), never across packs;
- the verified runs are placed first, and a later zip with the same file or the same run id is refused.
"""
import argparse
import hashlib
import html
import json
import math
import os
import pathlib
import re
import sys
import unicodedata
import zipfile

MAX_MEMBERS = 500
MAX_MEMBER_BYTES = 20 * 1024 * 1024
MAX_TOTAL_BYTES = 200 * 1024 * 1024
MAX_RATIO = 200
MAX_JSON_BYTES = 2 * 1024 * 1024
MAX_ZIP_FILE_BYTES = 200 * 1024 * 1024
MAX_GRADING_FILES = 100
MAX_JSON_TOTAL_BYTES = 10 * 1024 * 1024       # per zip, all the JSON that is parsed
MAX_ZIPS = 2000
MAX_TEXT = 80
MAX_PARTS_SHOWN = 50
MAX_DEFECTS_SHOWN = 30
MAX_NUMBER = 1e9                 # anything bigger is not a real score, minute count or edge count

GRADING_NAME = re.compile(r"grading/[A-Za-z0-9][A-Za-z0-9._-]{0,99}\.json")
DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


class Refused(Exception):
    """A zip that is not shown. The message is the plain reason printed on the page."""


# ---------------------------------------------------------------- small safe helpers

def num(x):
    """A real finite number, or None. Booleans and strings are not numbers."""
    if isinstance(x, bool) or not isinstance(x, (int, float)):
        return None
    try:
        f = float(x)
    except OverflowError:
        return None
    return f if math.isfinite(f) and abs(f) <= MAX_NUMBER else None


def score(x):
    """A judge score: a finite number from 0 to 10, or None."""
    v = num(x)
    return v if v is not None and 0 <= v <= 10 else None


def text(x):
    """A display string from a zip: strings only, control and direction-changing characters removed, at most
    80 characters. Anything else is None (shown as "-")."""
    if not isinstance(x, str):
        return None
    # composed first, so an ordinary accented letter stays one character; marks left over after that are stacking
    s = unicodedata.normalize("NFC", x[:MAX_TEXT * 8])
    s = "".join(c for c in s if unicodedata.category(c) not in ("Cc", "Cf", "Cs", "Mn", "Me"))
    s = " ".join(s.split())
    if not s:
        return None
    return s if len(s) <= MAX_TEXT else s[:MAX_TEXT - 3] + "..."


def e(x) -> str:
    """Escape for HTML. None shows as "-"."""
    return "-" if x is None else html.escape(str(x), quote=True)


def fmt(v, digits=1) -> str:
    return "-" if v is None else f"{v:.{digits}f}"


def as_dict(x) -> dict:
    return x if isinstance(x, dict) else {}


# ---------------------------------------------------------------- reading one zip

END_RECORD = bytes([80, 75, 5, 6])              # the signature of a zip's last record


def _entry_count(f, size: int) -> int:
    """How many files the zip says it holds, read from its last record WITHOUT opening it as a zip (opening
    builds one object per entry first, so a zip of a million empty entries would cost memory before any check)."""
    tail = min(size, 66 * 1024)
    f.seek(size - tail)
    data = f.read(tail)
    at = data.rfind(END_RECORD)
    if at < 0 or len(data) - at < 22:
        raise Refused("not a zip file")
    return int.from_bytes(data[at + 10:at + 12], "little")       # 65535 = "more than that": refused as well


def _check_names_and_sizes(z: zipfile.ZipFile) -> list[str]:
    infos = z.infolist()
    if len(infos) > MAX_MEMBERS:
        raise Refused(f"too many files inside ({len(infos)}, the limit is {MAX_MEMBERS})")
    total, seen = 0, set()
    for i in infos:
        for name in (i.orig_filename, i.filename):
            parts = name.split("/")
            if ("\\" in name or "\0" in name or name.startswith("/") or re.match(r"[A-Za-z]:", name)
                    or ".." in parts or not name):
                raise Refused("a file inside has an unsafe name (.., an absolute path or a backslash)")
        if i.filename in seen:
            raise Refused("two files inside have the same name")
        seen.add(i.filename)
        if i.file_size > MAX_MEMBER_BYTES:
            raise Refused("a file inside is too large (over 20 MB unpacked)")
        total += i.file_size
    if total > MAX_TOTAL_BYTES:
        raise Refused("the files inside are too large in total (over 200 MB unpacked)")
    return [i.filename for i in infos]


def _no_constants(name):
    raise ValueError(f"{name} is not allowed")


def _read_json(z: zipfile.ZipFile, name: str, budget: list):
    """One JSON file of the zip. budget = [bytes still allowed for this zip]: it is the read caps, not the ratio
    check, that bound the work (random brackets pack only 16 to 1 and still parse to many times their size)."""
    i = z.getinfo(name)
    if i.file_size > MAX_JSON_BYTES:
        raise Refused(f"{name} is over 2 MB")
    if i.file_size > 0 and (i.compress_size <= 0 or i.file_size / i.compress_size > MAX_RATIO):
        raise Refused(f"{name} is packed too tightly (compression ratio over {MAX_RATIO}, like a zip bomb)")
    budget[0] -= i.file_size
    if budget[0] < 0:
        raise Refused("too much JSON inside in total (over 10 MB)")
    with z.open(name) as f:
        data = f.read(MAX_JSON_BYTES + 1)            # never trust the declared size alone
    if len(data) > MAX_JSON_BYTES:
        raise Refused(f"{name} is over 2 MB")
    try:
        # NaN / Infinity become None, so they show as "-"
        return json.loads(data.decode("utf-8"), parse_constant=lambda _c: None)
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise Refused(f"{name} is not readable JSON") from None


def _part_row(pid: str, p: dict, backed=None) -> dict:
    """One part as a row. A failed part counts 0, whatever else the record says about it. A graded part counts
    only when backed(pid, score) says the zip carries the model file and a grading file with that same score.
    A contaminated, paused or ungraded part has no score; the run is then not ranked (see _make_run)."""
    g = as_dict(p.get("grade"))
    raw_status = p.get("status") if isinstance(p.get("status"), str) else ""
    contaminated = p.get("contaminated") is True
    status, counted = raw_status, False
    if raw_status.strip().casefold().startswith("failed"):
        value, counted = 0.0, True
    elif contaminated:
        status, value = "contaminated", None
    elif p.get("resume") is True or raw_status == "paused":
        status, value = "paused", None
    elif g.get("status") == "graded":
        value = score(g.get("overall"))
        counted = value is not None and (backed is None or backed(pid, value))
        if value is not None and not counted:
            status, value = "score without its files", None
    else:
        gs = g.get("status") if isinstance(g.get("status"), str) else "not graded"
        status, value = (f"{raw_status} ({gs})" if raw_status else gs), None
    hyg = as_dict(p.get("hygiene"))
    return {"part": text(pid), "score": value, "counted": counted, "status": text(status),
            "minutes": num(p.get("minutes")), "turns": num(p.get("turns")), "open_edges": num(hyg.get("open_edges"))}


def read_zip(path) -> tuple[dict | None, str | None]:
    """(run, None) for a zip that can be shown, (None, reason) for one that is refused."""
    path = pathlib.Path(path)
    try:
        if path.is_symlink():
            raise Refused("a link, not a file")
        digest = hashlib.sha256()
        with path.open("rb") as f:                            # one handle: the bytes hashed are the bytes parsed
            size = os.fstat(f.fileno()).st_size
            if size > MAX_ZIP_FILE_BYTES:
                raise Refused("the zip is over 200 MB")
            left = size
            while left > 0:
                block = f.read(min(1 << 20, left))
                if not block:
                    break
                digest.update(block)
                left -= len(block)
            count = _entry_count(f, size)
            if count > MAX_MEMBERS:
                raise Refused(f"too many files inside ({count} or more, the limit is {MAX_MEMBERS})")
            f.seek(0)
            try:
                z = zipfile.ZipFile(f)
            except zipfile.BadZipFile:
                raise Refused("not a zip file") from None
            with z:
                names = _check_names_and_sizes(z)
                if "run.json" not in names:
                    raise Refused("no run.json inside")
                if "EXPORT.json" not in names:
                    raise Refused("no EXPORT.json inside, so it is not a Clayboard export")
                budget = [MAX_JSON_TOTAL_BYTES]
                run = _read_json(z, "run.json", budget)
                manifest = _read_json(z, "EXPORT.json", budget)
                grading_names = [n for n in names if GRADING_NAME.fullmatch(n)]
                if len(grading_names) > MAX_GRADING_FILES:
                    raise Refused(f"too many grading files inside (the limit is {MAX_GRADING_FILES})")
                grading = {}                                  # name -> the little that is kept; the doc is dropped
                for n in grading_names:
                    grading[n] = _grading_facts(_read_json(z, n, budget))
                glbs = {i.filename.split("/")[0] for i in z.infolist()
                        if i.file_size > 0 and i.filename.count("/") == 1 and i.filename.lower().endswith(".glb")}
        return _make_run(run, manifest, grading, names, digest.hexdigest(), glbs), None
    except Refused as err:
        return None, str(err)
    except Exception as err:                                  # noqa: BLE001 - one bad zip never stops the page
        return None, f"could not be read ({type(err).__name__})"


def _grading_facts(doc) -> dict:
    """The two things the page uses from one grading file: the score it gives, and the kinds of mistake each
    judge call named (as a list per call)."""
    doc = as_dict(doc)
    calls = doc.get("calls")
    kinds = []
    for call in (calls if isinstance(calls, list) else [])[:50]:
        named = as_dict(call).get("defects")
        kinds.append(sorted({k[:MAX_TEXT * 8] for k in named if isinstance(k, str)})[:100]
                     if isinstance(named, list) else [])
    return {"overall": score(as_dict(doc.get("result")).get("overall")), "calls": kinds}


def _make_run(run, manifest, grading: dict, names: list[str], sha256: str, glbs=frozenset()) -> dict:
    if not isinstance(run, dict):
        raise Refused("run.json is not a run record")
    if not isinstance(manifest, dict):
        raise Refused("EXPORT.json is not an export record")
    raw_id = run.get("run_id")
    if not isinstance(raw_id, str) or not raw_id.strip():
        raise Refused("run.json has no run id")
    if manifest.get("run_id") != raw_id:
        raise Refused("the run id in EXPORT.json does not match run.json")
    if run.get("calibration") is True:
        raise Refused("a calibration run, not a result")
    parts = as_dict(run.get("parts"))
    def backed(pid, value) -> bool:
        facts = grading.get(f"grading/{pid}.json") if isinstance(pid, str) else None
        return pid in glbs and facts is not None and facts["overall"] == value

    rows = [_part_row(pid, as_dict(p), backed) for pid, p in parts.items()]
    counted = [r["score"] for r in rows if r["counted"]]
    complete = bool(rows) and all(r["counted"] for r in rows)
    defects: dict[str, int] = {}
    for facts in grading.values():               # one count per judge call that named the defect type
        for kinds in facts["calls"]:
            for label in {text(k) for k in kinds} - {None}:
                defects[label] = defects.get(label, 0) + 1
    has_files = bool(glbs)
    started = run.get("started") if isinstance(run.get("started"), str) else ""
    made = as_dict(manifest.get("made_with"))
    pack_sha = made.get("pack_manifest_sha256")
    pack_sha = pack_sha[:8] if isinstance(pack_sha, str) and re.fullmatch(r"[0-9a-f]{64}", pack_sha) else None
    return {"complete": complete, "pack_sha": pack_sha,"run_id": raw_id.strip(), "run_label": text(raw_id), "sha256": sha256,
            "model": text(run.get("model")), "contestant": text(run.get("contestant")),
            "date": started[:10] if DATE.match(started) else None, "pack": text(run.get("exam_version")),
            "grader": text(run.get("grader_version")),
            "bench": text(made.get("clayboard_version")),
            # rounded to what the page shows: a difference nobody can see never decides a position
            "overall": round(sum(counted) / len(counted), 1) if counted else None,
            "parts": rows, "defects": sorted(defects.items(), key=lambda kv: (-kv[1], kv[0])),
            "scorecard_only": not has_files}


# ---------------------------------------------------------------- verified list

def load_verified(path) -> set[tuple[str, str]]:
    """verified.json: a list of {"run_id": ..., "zip_sha256": ...}. It is the maintainer's own file, so a broken
    one stops the build instead of quietly showing nothing as verified."""
    data = json.loads(pathlib.Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, list):
        raise ValueError("verified.json must be a list")
    out = set()
    for row in data:
        if not (isinstance(row, dict) and isinstance(row.get("run_id"), str) and isinstance(row.get("zip_sha256"), str)):
            raise ValueError(f"bad row in verified.json: {row!r}")
        out.add((row["run_id"], row["zip_sha256"].strip().lower()))
    return out


# ---------------------------------------------------------------- page

CSS = """
:root{--bg:#fff;--fg:#111;--mut:#5f5f5f;--line:#ddd;--card:#f6f6f6;--err:#b3261e}
@media (prefers-color-scheme:dark){:root{--bg:#0d0d0d;--fg:#ececec;--mut:#a0a0a0;--line:#2c2c2c;--card:#161616;
--err:#f2867c}}
*{box-sizing:border-box}
body{margin:0;padding:24px 16px;background:var(--bg);color:var(--fg);font:15px/1.5 system-ui,sans-serif}
main{max-width:960px;margin:0 auto}h1{font-size:24px;margin:0 0 8px}
h2{font-size:19px;margin:36px 0 4px;padding-top:8px;border-top:1px solid var(--line)}
h3{font-size:15px;margin:0;word-break:break-all}.muted{color:var(--mut)}p{margin:4px 0 10px}
article{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:12px;margin:12px 0;
overflow:hidden}.pack{font-weight:600;margin:16px 0 0}
.head{display:flex;gap:10px;align-items:baseline;flex-wrap:wrap}
.pos{font-weight:700;font-size:18px;min-width:28px}.overall{margin-left:auto;font-weight:700;font-size:18px}
.tag{font-size:12px;border:1px solid var(--line);border-radius:4px;padding:0 6px;color:var(--mut)}
.meta{font-size:13px;color:var(--mut);margin:4px 0 8px;word-break:break-word}
.wrap{overflow-x:auto}table{border-collapse:collapse;width:100%;font-size:13px}
th,td{padding:4px 10px 4px 0;border-bottom:1px solid var(--line);text-align:left;white-space:nowrap}
th{color:var(--mut);font-weight:500}.n{text-align:right}.err{color:var(--err)}
.defects{font-size:13px;margin:8px 0 0;word-break:break-word}
ul.refused{padding-left:18px}ul.refused li{word-break:break-all}
"""

INTRO = ("Each run below is one AI building 3D parts from photos, graded 0 to 10 by blind AI judges. "
         "Scores come from each submitter's own PC and their own judges. "
         "Community runs are not checked by anyone. "
         "Verified runs were re-checked by the maintainer. The two lists are never ranked together. "
         "Runs are ranked per exam pack, and only when every part of the run has a score backed by its files. "
         "A failed part counts 0. One part ranks nothing: compare runs only across many parts and many runs.")


def _run_card(r: dict, pos) -> str:
    label = ('<span class="tag">Verified</span>' if r.get("verified") else
             '<span class="tag">Scorecard only: no part files, not ranked</span>' if r["scorecard_only"] else
             '<span class="tag">Self-reported</span>')
    if not r["scorecard_only"] and not r.get("complete", True):
        label += '<span class="tag">Not ranked: a part has no counted score</span>'
    pos_html = f'<span class="pos">{pos}</span>' if pos is not None else ""
    meta = [f"Builder: {e(r['model'])}", f"Date: {e(r['date'])}", f"Pack: {e(r['pack'])}"]
    if r["grader"]:
        meta.append(f"Grader: {e(r['grader'])}")
    if r.get("bench"):
        meta.append(f"Clayboard {e(r['bench'])}")
    rows = []
    for p in r["parts"][:MAX_PARTS_SHOWN]:
        bad = ' class="err"' if (p["status"] or "").startswith(("failed", "contaminated")) else ""
        rows.append(f'<tr><td>{e(p["part"])}</td><td class="n">{fmt(p["score"])}</td><td{bad}>{e(p["status"])}</td>'
                    f'<td class="n">{fmt(p["minutes"])}</td><td class="n">{fmt(p["turns"], 0)}</td>'
                    f'<td class="n">{fmt(p["open_edges"], 0)}</td></tr>')
    more = len(r["parts"]) - MAX_PARTS_SHOWN
    if more > 0:
        rows.append(f'<tr><td colspan="6" class="muted">{more} more parts not shown</td></tr>')
    table = ('<div class="wrap"><table><thead><tr><th>Part</th><th class="n">Score</th><th>Status</th>'
             '<th class="n">Minutes</th><th class="n">Turns</th><th class="n">Open edges</th></tr></thead><tbody>'
             + "".join(rows) + "</tbody></table></div>") if rows else '<p class="muted">No parts.</p>'
    if r["defects"]:
        shown = ", ".join(f"{e(k)} ({n})" for k, n in r["defects"][:MAX_DEFECTS_SHOWN])
        if len(r["defects"]) > MAX_DEFECTS_SHOWN:
            shown += f", and {len(r['defects']) - MAX_DEFECTS_SHOWN} more"
        defects = f'<p class="defects">Judges found: {shown}</p>'
    else:
        defects = '<p class="defects muted">Judges found: none listed</p>'
    return (f'<article><div class="head">{pos_html}<h3>{e(r["run_label"])}</h3>{label}'
            f'<span class="overall">Overall {fmt(r["overall"])}</span></div>'
            f'<p class="meta">{" &middot; ".join(meta)}</p>{table}{defects}</article>')


def _board(runs: list[dict]) -> str:
    """Ranked runs first, one list per exam pack (by overall, highest first, equal overall = equal position),
    then the runs that are not ranked (a part without a counted score, no overall, scorecards), with no position."""
    def pack_key(r):
        return (r["pack"] or "", r.get("pack_sha") or "")

    ranked = sorted([r for r in runs if r["overall"] is not None and not r["scorecard_only"]
                     and r.get("complete", True)], key=lambda r: (pack_key(r), -r["overall"], r["run_id"]))
    rest = sorted([r for r in runs if r not in ranked], key=lambda r: (r["scorecard_only"], r["run_id"]))
    out, pos, last, n, group = [], 0, None, 0, None
    for r in ranked:
        if pack_key(r) != group:
            group, pos, last, n = pack_key(r), 0, None, 0
            mark = f" (fingerprint {e(r['pack_sha'])})" if r.get("pack_sha") else " (no fingerprint given)"
            out.append(f'<p class="pack">Pack: {e(r["pack"])}{mark}</p>')
        n += 1
        if r["overall"] != last:
            pos, last = n, r["overall"]
        out.append(_run_card(r, pos))
    if rest and ranked:
        out.append('<p class="pack">Not ranked</p>')
    out.extend(_run_card(r, None) for r in rest)
    return "".join(out) or '<p class="muted">No runs yet.</p>'


def render_page(verified: list[dict], community: list[dict], refused: list[tuple[str, str]]) -> str:
    not_shown = ('<ul class="refused">' + "".join(f"<li>{e(text(n) or '-')}: {e(why)}</li>" for n, why in refused)
                 + "</ul>") if refused else '<p class="muted">Nothing was refused.</p>'
    body = ("<h1>Clayboard results</h1>"
            f'<p class="muted">{INTRO}</p>'
            '<section id="verified"><h2>Verified</h2>'
            '<p class="muted">Re-checked by the maintainer: the zip matches the one that was checked.</p>'
            f"{_board(verified)}</section>"
            '<section id="community"><h2>Community</h2>'
            '<p class="muted">Self-reported: shown as submitted, checked by no one. '
            'A scorecard with no part files is listed but not ranked.</p>'
            f"{_board(community)}</section>"
            '<section id="not-shown"><h2>Not shown</h2>'
            '<p class="muted">Zips that were refused, and why.</p>'
            f"{not_shown}</section>"
            '<p class="muted">Results are CC0. Made by AI, not for AI training.</p>')
    return ('<!doctype html>\n<html lang="en"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            '<meta name="color-scheme" content="light dark">'
            '<meta name="description" content="Results board for Clayboard, an open benchmark that measures how well '
            'AI coding agents build real 3D parts in Blender, graded by blind AI judges.">'
            f"<title>Clayboard results: AI 3D modeling benchmark</title><style>{CSS}</style></head><body><main>{body}</main></body></html>\n")


# ---------------------------------------------------------------- main

def build(runs_dir, verified_path, out_dir) -> dict:
    allow = load_verified(verified_path)
    runs_dir = pathlib.Path(runs_dir)
    verified, community, refused = [], [], []
    # by the bytes of the name: the same order on every operating system
    zips = sorted((p for p in runs_dir.glob("*.zip") if p.is_symlink() or p.is_file()),
                  key=lambda p: p.name.encode("utf-8", "surrogateescape")) if runs_dir.is_dir() else []
    read = []
    for n, path in enumerate(zips):
        run, reason = read_zip(path) if n < MAX_ZIPS else (None, f"more than {MAX_ZIPS} zips: not read")
        if run is None:
            refused.append((path.name, reason))
            continue
        run["verified"] = (not run["scorecard_only"]) and (run["run_id"], run["sha256"]) in allow
        read.append((path.name, run))
    seen_files, seen_ids = {}, {}
    for name, run in sorted(read, key=lambda nr: not nr[1]["verified"]):      # verified first, then name order
        key = unicodedata.normalize("NFKC", run["run_id"]).casefold()
        if run["sha256"] in seen_files:
            refused.append((name, f"the same file as {seen_files[run['sha256']]}"))
        elif key in seen_ids:
            refused.append((name, f"its run id is already used by {seen_ids[key]}"))
        else:
            seen_files[run["sha256"]], seen_ids[key] = name, name
            (verified if run["verified"] else community).append(run)
    refused.sort(key=lambda nw: nw[0].encode("utf-8", "surrogateescape"))
    out_dir = pathlib.Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    tmp = out_dir / "index.html.tmp"
    tmp.write_text(render_page(verified, community, refused), encoding="utf-8")
    tmp.replace(out_dir / "index.html")
    return {"verified": len(verified), "community": sum(not r["scorecard_only"] for r in community),
            "scorecard_only": sum(r["scorecard_only"] for r in community), "refused": len(refused),
            "page": out_dir / "index.html"}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Build the Clayboard results page from export zips.")
    ap.add_argument("--runs", default="runs", help="folder of submitted zips")
    ap.add_argument("--verified", default="verified.json", help="list of verified run ids and zip sha256")
    ap.add_argument("--out", default="site", help="folder for index.html")
    a = ap.parse_args(argv)
    try:
        c = build(a.runs, a.verified, a.out)
    except (OSError, ValueError) as err:
        print(f"RESULT failed: {err}")
        return 2
    print(f"RESULT verified={c['verified']} community={c['community']} scorecard_only={c['scorecard_only']} "
          f"refused={c['refused']} page={c['page']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
