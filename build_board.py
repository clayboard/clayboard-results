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
import datetime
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

CRITERIA = (("proportions", "Proportions"), ("real_parts", "Real parts"), ("depth", "Depth"),
            ("surface", "Surface"), ("features", "Features"), ("completeness", "Completeness"))
PACK_NAMES = {           # plain names for the packs the project ships; any other pack shows its id
    "real-v1": "Real parts: 5 hard aftermarket car parts from the sellers' photos",
    "starter-v1": "Starter: 1 simple part (a wheel spacer), to check that everything works",
}
MODEL_NAMES = {          # plain names for known builders; anything else shows as submitted
    "claude-fable-5-2": "Claude Fable 5.2", "claude-opus-5-5": "Claude Opus 5.5",
    "claude-sonnet-5-5": "Claude Sonnet 5.5", "gpt-6.2-astra": "GPT-6.2 Astra (Codex)",
}
# Public release day of each known model, with the page that reported it on that day. A model missing here shows
# "age unknown" and never enters the launch-week comparison. Never guess a date: add one only with a source.
MODEL_RELEASES = {
    "claude-fable-5-2": ("2026-11-09", "https://9to5mac.com/2026/11/09/anthropic-upgrades-claude-with-new-fable-5-2-model-details-here/"),
    "gpt-6.2-astra": ("2026-11-17", "https://9to5mac.com/2026/11/17/openai-upgrades-chatgpt-and-codex-with-new-gpt-6-2-astra-and-sol-models/"),
}
LAUNCH_WEEK_DAYS = 7             # a run this many days or fewer after the model's release counts as launch week
MIN_RUNS_TO_TELL = 3             # fewer runs than this on either side: the page says "too few runs to tell"
POSTMORTEM_URL = "https://www.anthropic.com/engineering/a-postmortem-of-three-recent-issues"
MAX_SERIES = 8                   # one colour per run in a pack chart; more runs fold out of the chart (cards stay)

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
    sc = as_dict(as_dict(doc.get("result")).get("scores"))
    criteria = {k: score(sc.get(k)) for k, _ in CRITERIA if score(sc.get(k)) is not None}
    return {"overall": score(as_dict(doc.get("result")).get("overall")), "calls": kinds, "criteria": criteria}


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
    crit_sum: dict[str, list[float]] = {}
    for r in rows:
        facts = grading.get(f"grading/{r['part']}.json")
        if r["counted"] and r["score"] is not None and facts:
            for k, v in facts.get("criteria", {}).items():
                crit_sum.setdefault(k, []).append(v)
    criteria = [(label, round(sum(crit_sum[k]) / len(crit_sum[k]), 1)) for k, label in CRITERIA if k in crit_sum]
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
            "parts": rows, "criteria": criteria, "defects": sorted(defects.items(), key=lambda kv: (-kv[1], kv[0])),
            "scorecard_only": not has_files,
            "age_days": model_age(text(run.get("model")), started[:10] if DATE.match(started) else None)}


def model_age(model, date) -> int | None:
    """Days from the model's public release to the run's start day; None when either day is unknown, or the run
    claims a day before the release (a wrong clock or a wrong model name: not evidence of anything)."""
    rel = MODEL_RELEASES.get(model or "")
    if not rel or not date:
        return None
    try:
        days = (datetime.date.fromisoformat(date) - datetime.date.fromisoformat(rel[0])).days
    except ValueError:
        return None
    return days if days >= 0 else None


def _age_text(days) -> str:
    if days is None:
        return "age unknown"
    return "launch week" if days <= LAUNCH_WEEK_DAYS else f"{days} days old"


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

CSS = """.chart.narrow{display:none}
@media (max-width:600px){.chart.wide{display:none}.chart.narrow{display:block}.lb .opt{display:none}
table.lb td.barcell{width:64px}table.lb .mini{width:60px}table.lb{font-size:14px}}
h3.pack{font-size:17px;margin:22px 0 2px;word-break:normal}.packid{font-size:12px;font-weight:400;color:var(--mut)}
.lead{font-size:17px;margin:0 0 6px}.rules{margin:0 0 8px;font-size:14px}.rules ul{margin:6px 0;padding-left:20px}
details>summary{cursor:pointer}.rules>summary,#not-shown summary{color:var(--mut)}
details.run{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:10px 12px;margin:8px 0}
details.run>summary{list-style:none}details.run>summary::-webkit-details-marker{display:none}
details.run>summary .head::after{content:"Show";margin-left:8px;font-size:12px;color:var(--mut)}
details.run[open]>summary .head::after{content:"Hide"}
table.lb{font-size:15px;margin:6px 0 4px}table.lb td{padding:6px 10px 6px 0}.lb .rank{color:var(--mut);width:24px}
.lb .who{font-weight:600}.lb .big{font-weight:700;font-size:17px}.barcell{width:110px}
.mini{width:100px;height:10px;display:block}.mini .track{fill:var(--line)}
.sr{position:absolute;width:1px;height:1px;overflow:hidden;clip:rect(0 0 0 0)}
.hint{font-size:13px;color:var(--mut);margin:14px 0 0}
:root{--s0:#2a78d6;--s1:#2a78d6;--s2:#eb6834;--s3:#1baf7a;--s4:#eda100;--s5:#e87ba4;--s6:#008300;--s7:#6250d6;
--s8:#e34948}
@media (prefers-color-scheme:dark){:root{--s0:#3987e5;--s1:#3987e5;--s2:#d95926;--s3:#199e70;--s4:#c98500;
--s5:#d55181;--s6:#0ca30c;--s7:#9085e9;--s8:#e66767}}
.fig{margin:12px 0 4px}.fig figcaption{font-size:13px;font-weight:600;margin:0 0 4px}
.fig.small{max-width:480px}.chart{width:100%;height:auto;display:block;font:12px system-ui,sans-serif}
.chart .grid{stroke:var(--line);stroke-width:1}.chart .tick{fill:var(--mut);font-size:11px}
.chart .lab{fill:var(--fg)}.chart .val{fill:var(--fg);font-weight:600}.chart .hit{fill:transparent}
.chart g:hover .val{text-decoration:underline}
.s0{fill:var(--s0)}.s1{fill:var(--s1)}.s2{fill:var(--s2)}.s3{fill:var(--s3)}.s4{fill:var(--s4)}.s5{fill:var(--s5)}
.s6{fill:var(--s6)}.s7{fill:var(--s7)}.s8{fill:var(--s8)}
.legend{display:flex;flex-wrap:wrap;gap:4px 16px;font-size:13px;margin:0 0 6px}
.legend span{display:inline-flex;align-items:center;gap:6px}
.k{display:inline-block;width:10px;height:10px;border-radius:2px;background:var(--s1)}
.k.s2{background:var(--s2)}.k.s3{background:var(--s3)}.k.s4{background:var(--s4)}.k.s5{background:var(--s5)}
.k.s6{background:var(--s6)}.k.s7{background:var(--s7)}.k.s8{background:var(--s8)}
@media (forced-colors:active){.chart path,.chart rect:not(.hit){fill:CanvasText}}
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
.chart .band{fill:var(--line);opacity:.5}ul.plain{padding-left:18px;margin:4px 0 10px}
ul.refused{padding-left:18px}ul.refused li{word-break:break-all}
"""

LEAD = ("An AI builds a real car part in Blender from the seller's photos. Blind AI judges score the part "
        "from 0 to 10. Higher is better.")
RULES = ("Scores come from each submitter's own PC and their own judges.",
         "Community runs are checked by no one. Verified runs were re-checked by the maintainer; the two lists are "
         "never ranked together.",
         "Runs are ranked per exam pack, and only when every part of the run has a score backed by its files.",
         "A failed part counts 0.",
         "One part ranks nothing: compare runs only across many parts and many runs.")
INTRO = ("Each run below is one AI building 3D parts from photos, graded 0 to 10 by blind AI judges. "
         "Scores come from each submitter's own PC and their own judges. "
         "Community runs are not checked by anyone. "
         "Verified runs were re-checked by the maintainer. The two lists are never ranked together. "
         "Runs are ranked per exam pack, and only when every part of the run has a score backed by its files. "
         "A failed part counts 0. One part ranks nothing: compare runs only across many parts and many runs.")


# ---------------------------------------------------------------- charts (inline SVG, no scripts)

CH_W, CH_LABEL, CH_PAD = 720, 120, 44        # viewBox width, left label column, right room for the value
PHONE_W = 360                                 # the phone copy of a pack chart, drawn 1:1 on a 390 px screen
SMALL_W = 480                                 # the criteria chart: drawn 1:1 in its 480 px column
BAR, BAR_GAP, ROW_GAP = 14, 2, 14            # bar thickness, surface gap between a part's bars, gap between parts


def _x(v: float, w: int = CH_W) -> float:
    return CH_LABEL + (w - CH_LABEL - CH_PAD) * max(0.0, min(10.0, v)) / 10.0


def _bar(y: float, v: float, cls: str, tip: str, w: int = CH_W) -> str:
    """A horizontal bar from 0: square at the baseline, 4 px rounded data end. Its tooltip is the SVG title, on a
    hit target as wide as the plot."""
    x0, x1 = _x(0, w), _x(v, w)
    rr = min(4.0, (x1 - x0) / 2, BAR / 2)
    if x1 - x0 <= 0.5:
        shape = f'<rect class="{cls}" x="{x0:.1f}" y="{y:.1f}" width="1" height="{BAR}"/>'
    else:
        shape = (f'<path class="{cls}" d="M{x0:.1f},{y:.1f}H{x1 - rr:.1f}Q{x1:.1f},{y:.1f} {x1:.1f},{y + rr:.1f}'
                 f'V{y + BAR - rr:.1f}Q{x1:.1f},{y + BAR:.1f} {x1 - rr:.1f},{y + BAR:.1f}H{x0:.1f}Z"/>')
    return (f'<g><title>{tip}</title><rect class="hit" x="{x0:.1f}" y="{y - BAR_GAP / 2:.1f}" '
            f'width="{w - CH_LABEL:.1f}" height="{BAR + BAR_GAP}"/>{shape}'
            f'<text class="val" x="{x1 + 6:.1f}" y="{y + BAR - 3:.1f}">{fmt(v)}</text></g>')


def _axis(top: float, bottom: float, w: int = CH_W) -> str:
    out = []
    for v in (0, 2, 4, 6, 8, 10):
        x = _x(v, w)
        out.append(f'<line class="grid" x1="{x:.1f}" y1="{top:.1f}" x2="{x:.1f}" y2="{bottom:.1f}"/>'
                   f'<text class="tick" x="{x:.1f}" y="{bottom + 14:.1f}" text-anchor="middle">{v}</text>')
    return "".join(out)


def _svg(height: float, label: str, inner: str, w: int = CH_W) -> str:
    return (f'<svg class="chart" viewBox="0 0 {w} {height:.0f}" role="img" aria-label="{e(label)}">'
            f"{inner}</svg>")


def _pack_chart(runs: list[dict]) -> str:
    """The wide copy for desktop and a narrow copy drawn 1:1 on a phone (CSS shows one), so text stays readable."""
    wide = _pack_svg(runs, CH_W)
    return _join(wide, _pack_svg(runs, PHONE_W)) if wide else ""


def _join(wide, narrow) -> str:
    (head, w_svg, more), (_, n_svg, _) = wide, narrow
    return (head + w_svg.replace('<svg class="chart"', '<svg class="chart wide"', 1)
            + n_svg.replace('<svg class="chart"', '<svg class="chart narrow"', 1) + more + "</figure>")


def _pack_svg(runs: list[dict], w: int):
    """Score per part, one bar per ranked run of this pack (colour = that run's place in the ranking). The run
    cards below carry every number as a table."""
    series = runs[:MAX_SERIES]
    names = []
    for r in series:
        name = _who(r)
        names.append(f"{name} ({r['date']})" if sum(1 for q in series if _who(q) == name) > 1 else name)
    parts: list[str] = []
    for r in series:
        for p in r["parts"][:MAX_PARTS_SHOWN]:
            if p["part"] and p["part"] not in parts:
                parts.append(p["part"])
    if not parts:
        return None
    band = len(series) * BAR + (len(series) - 1) * BAR_GAP
    top, body = 6, []
    y = top
    for part in parts:
        body.append(f'<text class="lab" x="{CH_LABEL - 8}" y="{y + band / 2 + 4:.1f}" text-anchor="end">'
                    f"{e(part)}</text>")
        for i, r in enumerate(series):
            row = next((p for p in r["parts"] if p["part"] == part), None)
            by = y + i * (BAR + BAR_GAP)
            if row is None or row["score"] is None:
                body.append(f'<text class="tick" x="{_x(0, w) + 4:.1f}" y="{by + BAR - 3:.1f}">'
                            f"{e(names[i])}: no score</text>")
                continue
            body.append(_bar(by, row["score"], f"s{i + 1}", e(f"{names[i]}, {part}: {fmt(row['score'])} / 10"), w))
        y += band + ROW_GAP
    bottom = y - ROW_GAP + 4
    legend = ""
    if len(series) > 1:
        legend = ('<p class="legend">' + "".join(
            f'<span><i class="k s{i + 1}"></i>{e(n)} &middot; overall {fmt(r["overall"])}</span>'
            for i, (n, r) in enumerate(zip(names, series))) + "</p>")
    more = (f'<p class="muted">{len(runs) - MAX_SERIES} more runs are listed below, not drawn.</p>'
            if len(runs) > MAX_SERIES else "")
    title = "Score by part, 0 to 10" + ("" if len(series) > 1 else f": {e(names[0])}")
    svg = _svg(bottom + 20, "Score by part for each run of this pack", _axis(top - 2, bottom, w) + "".join(body), w)
    return (f'<figure class="fig"><figcaption>{title}</figcaption>{legend}', svg, more)


def _criteria_chart(r: dict) -> str:
    """What the judges scored, averaged over the run's counted parts. One series: no legend, neutral ink."""
    crit = r.get("criteria") or []
    if not crit:
        return ""
    top, body = 4, []
    y = top
    for label, v in crit:
        body.append(f'<text class="lab" x="{CH_LABEL - 8}" y="{y + BAR - 3:.1f}" text-anchor="end">{e(label)}</text>')
        body.append(_bar(y, v, "s0", e(f"{label}: {fmt(v)} / 10"), SMALL_W))
        y += BAR + 10
    bottom = y - 6
    return ('<figure class="fig small"><figcaption>What the judges scored, averaged over its parts</figcaption>'
            f'{_svg(bottom + 20, "Judge criteria averages for this run", _axis(top - 2, bottom, SMALL_W) + "".join(body), SMALL_W)}'
            "</figure>")


def _who(r: dict) -> str:
    raw = r["model"] or r["contestant"] or r["run_label"] or "run"
    return MODEL_NAMES.get(raw, raw)


def _mini_bar(v) -> str:
    if v is None:
        return ""
    w = 100 * max(0.0, min(10.0, v)) / 10
    return (f'<svg class="mini" viewBox="0 0 100 10" aria-hidden="true"><rect class="track" width="100" height="10" '
            f'rx="2"/><rect class="s0" width="{w:.1f}" height="10" rx="2"/></svg>')


def _leaderboard(runs: list[dict]) -> str:
    """The skim view: one line per ranked run of a pack."""
    rows = []
    pos, last = 0, None
    for n, r in enumerate(runs, 1):
        if r["overall"] != last:
            pos, last = n, r["overall"]
        done = sum(1 for q in r["parts"] if q["counted"])
        tag = "Verified" if r.get("verified") else "Self-reported"
        rows.append(f'<tr><td class="n rank">{pos}</td><td class="who">{e(_who(r))}</td>'
                    f'<td class="n big">{fmt(r["overall"])}</td><td class="barcell">{_mini_bar(r["overall"])}</td>'
                    f'<td class="n">{done}/{len(r["parts"])}</td><td class="opt">{e(r["date"])}</td>'
                    f'<td class="opt">{e(_age_text(r.get("age_days")))}</td>'
                    f'<td class="opt"><span class="tag">{tag}</span></td></tr>')
    return ('<div class="wrap"><table class="lb"><thead><tr><th class="n">#</th><th>AI</th><th class="n">Score</th>'
            '<th><span class="sr">bar</span></th><th class="n">Parts</th><th class="opt">Date</th><th class="opt">Model age</th><th class="opt"></th></tr></thead><tbody>'
            + "".join(rows) + "</tbody></table></div>")


def _run_card(r: dict, pos) -> str:
    label = ('<span class="tag">Verified</span>' if r.get("verified") else
             '<span class="tag">Scorecard only: no part files, not ranked</span>' if r["scorecard_only"] else
             '<span class="tag">Self-reported</span>')
    if not r["scorecard_only"] and not r.get("complete", True):
        label += '<span class="tag">Not ranked: a part has no counted score</span>'
    pos_html = f'<span class="pos">{pos}</span>' if pos is not None else ""
    meta = [f"Builder: {e(r['model'])}", f"Date: {e(r['date'])}", f"Pack: {e(r['pack'])}"]
    rel = MODEL_RELEASES.get(r["model"] or "")
    age = r.get("age_days")
    meta.append(f"Model age: {age} days after its release on {e(rel[0])}" if age is not None and rel
                else "Model age: unknown")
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
    return (f'<details class="run"><summary><div class="head">{pos_html}<h3>{e(r["run_label"])}</h3>{label}'
            f'<span class="overall">Overall {fmt(r["overall"])}</span></div></summary>'
            f'<p class="meta">{" &middot; ".join(meta)}</p>{table}{_criteria_chart(r)}{defects}</details>')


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
            mark = f"fingerprint {e(r['pack_sha'])}" if r.get("pack_sha") else "no fingerprint given"
            plain = PACK_NAMES.get(r["pack"] or "")
            name = e(plain) if plain else f"Pack: {e(r['pack'])}"
            out.append(f'<h3 class="pack">{name} <span class="packid">{e(r["pack"])}, {mark}</span></h3>')
            members = [q for q in ranked if pack_key(q) == group]
            out.append(_leaderboard(members))
            out.append(_pack_chart(members))
            out.append('<p class="hint">Each run in full (every part, what the judges scored, what they '
                       'found wrong):</p>')
        n += 1
        if r["overall"] != last:
            pos, last = n, r["overall"]
        out.append(_run_card(r, pos))
    if rest and ranked:
        out.append('<p class="pack">Not ranked</p>')
    out.extend(_run_card(r, None) for r in rest)
    return "".join(out) or '<p class="muted">No runs yet.</p>'


# ---------------------------------------------------------------- launch week vs later

LAUNCH_NOTE = ("Some people think AI models get worse a few weeks after launch. The labs say they do not quietly "
               "weaken a model. Anthropic did publish a postmortem of infrastructure bugs that lowered answer "
               "quality for some requests in 2025. This section only shows the scores: same pack, the model's "
               "first 7 days against later. It says nothing until there are enough runs on both sides.")
AGE_W, AGE_H, AGE_L, AGE_B = 720, 170, 40, 26      # score-vs-age dot chart: width, height, left and bottom room


def _ranked(runs: list[dict]) -> list[dict]:
    return [r for r in runs if r["overall"] is not None and not r["scorecard_only"] and r.get("complete", True)]


def _mean_sd(xs: list[float]) -> tuple[float, float]:
    m = sum(xs) / len(xs)
    sd = math.sqrt(sum((x - m) ** 2 for x in xs) / (len(xs) - 1)) if len(xs) > 1 else 0.0
    return m, sd


def launch_verdict(early: list[float], later: list[float]) -> str:
    """Plain words for one model on one pack. A difference is called only with MIN_RUNS_TO_TELL runs on both
    sides and a gap of more than twice its standard error; otherwise it is run-to-run noise."""
    if len(early) < MIN_RUNS_TO_TELL or len(later) < MIN_RUNS_TO_TELL:
        return (f"Too few runs to tell: {len(early)} in launch week, {len(later)} later. "
                f"Needs at least {MIN_RUNS_TO_TELL} of each.")
    (m1, s1), (m2, s2) = _mean_sd(early), _mean_sd(later)
    diff = m2 - m1
    se = math.sqrt(s1 ** 2 / len(early) + s2 ** 2 / len(later))
    if abs(diff) <= 2 * se or abs(diff) < 0.05:
        return (f"No clear difference: launch week {fmt(m1)}, later {fmt(m2)}. The gap is within normal "
                f"run-to-run spread.")
    way = "lower" if diff < 0 else "higher"
    return (f"Later runs score {fmt(abs(diff))} {way} than launch week ({fmt(m2)} vs {fmt(m1)}), more than the "
            f"normal run-to-run spread. Scores alone do not say why.")


def _age_svg(runs: list[dict], W: int) -> str:
    """Every ranked run of one model on one pack as a dot: across = days since release, up = overall score.
    The launch week is shaded."""
    pts = [(r["age_days"], r["overall"], r) for r in runs if r.get("age_days") is not None]
    if not pts:
        return ""
    span = max(30, max(a for a, _, _ in pts) + 2)
    pw, ph = W - AGE_L - 12, AGE_H - AGE_B - 8
    def x(a): return AGE_L + pw * a / span
    def y(s): return 8 + ph * (1 - max(0.0, min(10.0, s)) / 10)
    out = [f'<rect class="band" x="{x(0):.1f}" y="8" width="{x(LAUNCH_WEEK_DAYS + 0.5) - x(0):.1f}" height="{ph}"/>',
           f'<text class="tick" x="{x(0) + 4:.1f}" y="20">launch week</text>']
    for s in (0, 5, 10):
        out.append(f'<line class="grid" x1="{AGE_L}" y1="{y(s):.1f}" x2="{W - 12}" y2="{y(s):.1f}"/>'
                   f'<text class="tick" x="{AGE_L - 6}" y="{y(s) + 4:.1f}" text-anchor="end">{s}</text>')
    step = (7 if W > 500 else 14) if span <= 70 else 30
    for a in range(0, span + 1, step):
        out.append(f'<text class="tick" x="{x(a):.1f}" y="{AGE_H - 8}" text-anchor="middle">{a}</text>')
    for a, s, r in pts:
        out.append(f'<g><title>{e(r["run_label"])}: {fmt(s)} / 10, {a} days after release</title>'
                   f'<circle class="s1" cx="{x(a):.1f}" cy="{y(s):.1f}" r="5"/></g>')
    return _svg(AGE_H, "Score by model age for each run", "".join(out), W)


def _age_chart(runs: list[dict]) -> str:
    wide = _age_svg(runs, AGE_W)
    if not wide:
        return ""
    return ('<figure class="fig"><figcaption>Each run: score (up) by days since the model came out (across)'
            '</figcaption>' + wide.replace('<svg class="chart"', '<svg class="chart wide"', 1)
            + _age_svg(runs, PHONE_W).replace('<svg class="chart"', '<svg class="chart narrow"', 1) + "</figure>")


def _launch_pair(early: list[float], later: list[float]) -> str:
    rows, y = [], 4
    for label, xs in ((f"Launch week ({len(early)})", early), (f"Later ({len(later)})", later)):
        rows.append(f'<text class="lab" x="{CH_LABEL - 8}" y="{y + BAR - 3:.1f}" text-anchor="end">{e(label)}</text>')
        if xs:
            m, _ = _mean_sd(xs)
            rows.append(_bar(y, m, "s0", e(f"{label}: average {fmt(m)} / 10"), SMALL_W))
        else:
            rows.append(f'<text class="tick" x="{_x(0, SMALL_W) + 4:.1f}" y="{y + BAR - 3:.1f}">no runs yet</text>')
        y += BAR + 10
    return ('<figure class="fig small"><figcaption>Average score, number of runs in brackets</figcaption>'
            + _svg(y + 14, "Launch week against later", _axis(2, y - 6, SMALL_W) + "".join(rows), SMALL_W)
            + "</figure>")


def _launch_section(runs: list[dict]) -> str:
    """One block per model and pack. Verified and self-reported runs are pooled here (an average, not a ranking)."""
    ranked = _ranked(runs)
    groups: dict[tuple, list[dict]] = {}
    for r in ranked:
        groups.setdefault((_who(r), r["pack"] or "", r.get("pack_sha") or ""), []).append(r)
    week = sorted((r for r in ranked if r.get("age_days") is not None and r["age_days"] <= LAUNCH_WEEK_DAYS),
                  key=lambda r: (-r["overall"], r["run_id"]))
    out = [f'<p class="muted">{e(LAUNCH_NOTE)} <a href="{e(POSTMORTEM_URL)}">The postmortem</a>.</p>']
    if week:
        out.append('<h3 class="pack">Runs in a model\'s first 7 days</h3><ul class="plain">' + "".join(
            f'<li>{e(_who(r))}, {e(PACK_NAMES.get(r["pack"] or "", r["pack"]))}: {fmt(r["overall"])} '
            f'({r["age_days"]} days after release)</li>' for r in week) + "</ul>")
    else:
        out.append('<p class="muted">No run so far was made in its model\'s first 7 days.</p>')
    for (who, pack, _), rs in sorted(groups.items()):
        early = [r["overall"] for r in rs if r.get("age_days") is not None and r["age_days"] <= LAUNCH_WEEK_DAYS]
        later = [r["overall"] for r in rs if r.get("age_days") is not None and r["age_days"] > LAUNCH_WEEK_DAYS]
        unknown = sum(1 for r in rs if r.get("age_days") is None)
        out.append(f'<h3 class="pack">{e(who)} <span class="packid">{e(pack)}</span></h3>')
        out.append(f"<p>{e(launch_verdict(early, later))}</p>")
        if unknown:
            out.append(f'<p class="muted">{unknown} runs have no known model release date and are left out.</p>')
        out.append(_launch_pair(early, later) + _age_chart(rs))
    rel = "".join(f'<li>{e(MODEL_NAMES.get(m, m))}: {e(d)} (<a href="{e(u)}">source</a>)</li>'
                  for m, (d, u) in sorted(MODEL_RELEASES.items(), key=lambda kv: kv[1][0]))
    out.append(f'<details class="rules"><summary>Release dates used</summary><ul>{rel}</ul></details>')
    return "".join(out)


def render_page(verified: list[dict], community: list[dict], refused: list[tuple[str, str]]) -> str:
    not_shown = ('<ul class="refused">' + "".join(f"<li>{e(text(n) or '-')}: {e(why)}</li>" for n, why in refused)
                 + "</ul>") if refused else '<p class="muted">Nothing was refused.</p>'
    rules = "".join(f"<li>{e(x)}</li>" for x in RULES)
    verified_html = (_board(verified) if verified else '<p class="muted">No verified runs yet.</p>')
    body = ("<h1>Clayboard results</h1>"
            f'<p class="lead">{e(LEAD)}</p>'
            f'<details class="rules"><summary>How scoring works</summary><ul>{rules}</ul></details>'
            '<section id="community"><h2>Community</h2>'
            '<p class="muted">Self-reported: shown as submitted, checked by no one. '
            'A scorecard with no part files is listed but not ranked.</p>'
            f"{_board(community)}</section>"
            '<section id="verified"><h2>Verified</h2>'
            '<p class="muted">Re-checked by the maintainer: the zip matches the one that was checked.</p>'
            f"{verified_html}</section>"
            '<section id="launch-week"><h2>Launch week vs later</h2>'
            f"{_launch_section(verified + community)}</section>"
            '<section id="not-shown"><details><summary>Not shown: zips that were refused, and why</summary>'
            f"{not_shown}</details></section>"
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
