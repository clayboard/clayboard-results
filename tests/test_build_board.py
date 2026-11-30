"""Tests for build_board.py. Every zip is made here in tmp_path, shaped like a real Clayboard export."""
import hashlib
import json
import pathlib
import re
import sys
import zipfile

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import build_board  # noqa: E402


def run_doc(run_id="2026-11-12-claude-a-cold", model="claude-a", overall=None, parts=None, **extra):
    parts = parts if parts is not None else {
        "flange": {"status": "done", "minutes": 12.5, "turns": 30, "contaminated": False,
                   "hygiene": {"solids": 1, "open_edges": 0}, "grade": {"status": "graded", "overall": 6.0}}}
    doc = {"run_id": run_id, "contestant": "claude", "model": model, "mode": "cold", "exam_version": "demo-v1",
           "context": "scratch", "grader_version": "g-abc123", "started": "2026-11-12T10:00:00+00:00",
           "overall": overall, "parts": parts}
    doc.update(extra)
    return doc


def grade_doc(pid, defects=("flat-detail",), overall=6.0):
    return {"part_id": pid, "result": {"status": "graded", "overall": overall},
            "calls": [{"member": "judge-1", "scores": {"depth": 5}, "overall": 6, "defects": list(defects),
                       "pass_2m": True, "pass_05m": False}]}


def make_zip(path, run=None, grading=None, files=True, export=True, extra=None, run_text=None,
             compression=zipfile.ZIP_DEFLATED):
    run = run if run is not None else run_doc()
    members = {}
    if run_text is not None:
        members["run.json"] = run_text
    elif run is not False:
        members["run.json"] = json.dumps(run)
    pids = list((run or {}).get("parts", {})) if isinstance(run, dict) else []
    def claimed(pid):                 # a real export's grading file gives the same score as run.json
        g = run["parts"][pid].get("grade") if isinstance(run["parts"][pid], dict) else None
        return g.get("overall") if isinstance(g, dict) else None
    for pid, doc in (grading if grading is not None else
                     {p: grade_doc(p, overall=claimed(p)) for p in pids}).items():
        members[f"grading/{pid}.json"] = json.dumps(doc)
    if files:
        for pid in pids:
            members[f"{pid}/part.glb"] = b"glTF-binary"
            members[f"{pid}/renders/front.png"] = b"\x89PNG-not-really"
    members.update(extra or {})
    if export:
        rid = run.get("run_id") if isinstance(run, dict) else "x"
        members["EXPORT.json"] = json.dumps({"exported_at": "2026-11-12T12:00:00+00:00", "run_id": rid,
                                             "with_logs": False, "made_by_ai": True,
                                             "not_for_ai_training": True, "files": sorted(members)})
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", compression) as z:
        for name, data in members.items():
            z.writestr(name, data)
    return path


def sha(path):
    return hashlib.sha256(pathlib.Path(path).read_bytes()).hexdigest()


def build(tmp_path, verified=()):
    vf = tmp_path / "verified.json"
    vf.write_text(json.dumps(list(verified)), encoding="utf-8")
    out = tmp_path / "site"
    code = build_board.main(["--runs", str(tmp_path / "runs"), "--verified", str(vf), "--out", str(out)])
    assert code == 0
    return (out / "index.html").read_text(encoding="utf-8")


def section(page, name):
    """The HTML of one section: <section id="verified"> ... </section>."""
    m = re.search(rf'<section id="{name}">(.*?)</section>', page, re.S)
    assert m, name
    return m.group(1)


# ------------------------------------------------------------------ the two boards

def test_verified_needs_both_run_id_and_sha(tmp_path):
    a = make_zip(tmp_path / "runs" / "a.zip", run_doc("run-a"))
    make_zip(tmp_path / "runs" / "b.zip", run_doc("run-b"))
    make_zip(tmp_path / "runs" / "c.zip", run_doc("run-c"))
    page = build(tmp_path, [{"run_id": "run-a", "zip_sha256": sha(a)},
                            {"run_id": "run-b", "zip_sha256": "0" * 64},          # right id, wrong sha
                            {"run_id": "run-x", "zip_sha256": sha(a)}])           # right sha, wrong id
    ver, com = section(page, "verified"), section(page, "community")
    assert "run-a" in ver and "run-a" not in com
    assert "run-b" in com and "run-b" not in ver
    assert "run-c" in com and "run-c" not in ver


def test_community_and_verified_are_never_one_ranking(tmp_path):
    a = make_zip(tmp_path / "runs" / "a.zip", run_doc("run-a", parts={
        "p": {"status": "done", "grade": {"status": "graded", "overall": 3.0}}}))
    make_zip(tmp_path / "runs" / "b.zip", run_doc("run-b", parts={
        "p": {"status": "done", "grade": {"status": "graded", "overall": 9.0}}}))
    page = build(tmp_path, [{"run_id": "run-a", "zip_sha256": sha(a)}])
    ver, com = section(page, "verified"), section(page, "community")
    # each board numbers its own runs from 1: the higher community score does not push the verified run down
    assert '<span class="pos">1</span>' in ver and '<span class="pos">1</span>' in com
    assert "run-b" not in ver


def test_sorted_by_overall_descending(tmp_path):
    for rid, score in (("low", 2.0), ("high", 8.0), ("mid", 5.0)):
        make_zip(tmp_path / "runs" / f"{rid}.zip", run_doc(rid, parts={
            "p": {"status": "done", "grade": {"status": "graded", "overall": score}}}))
    com = section(build(tmp_path), "community")
    assert com.index("<h3>high") < com.index("<h3>mid") < com.index("<h3>low")


def test_scorecard_only_is_listed_but_not_ranked(tmp_path):
    make_zip(tmp_path / "runs" / "card.zip", run_doc("card-run", parts={
        "p": {"status": "done", "grade": {"status": "graded", "overall": 9.9}}}), files=False)
    make_zip(tmp_path / "runs" / "full.zip", run_doc("full-run", parts={
        "p": {"status": "done", "grade": {"status": "graded", "overall": 1.0}}}))
    page = build(tmp_path)
    com = section(page, "community")
    assert com.index("full-run") < com.index("card-run")              # below, despite the higher score
    card = com[com.index("card-run") - 400:com.index("card-run") + 400]
    assert "scorecard only" in card.lower()
    assert com.count('<span class="pos">') == 1                         # only the full run has a position


def test_scorecard_only_even_when_listed_as_verified(tmp_path):
    a = make_zip(tmp_path / "runs" / "card.zip", run_doc("card-run"), files=False)
    page = build(tmp_path, [{"run_id": "card-run", "zip_sha256": sha(a)}])
    assert "card-run" not in section(page, "verified") and "card-run" in section(page, "community")


def test_failed_part_counts_zero(tmp_path):
    make_zip(tmp_path / "runs" / "a.zip", run_doc("run-a", overall=9.0, parts={
        "good": {"status": "done", "grade": {"status": "graded", "overall": 8.0}},
        "bad": {"status": "failed: timeout", "turns": None, "grade": None}}))
    run, reason = build_board.read_zip(tmp_path / "runs" / "a.zip")
    assert reason is None
    assert run["overall"] == pytest.approx(4.0)          # (8 + 0) / 2, not the 9.0 the zip claims
    bad = next(p for p in run["parts"] if p["part"] == "bad")
    assert bad["score"] == 0


def test_a_run_with_a_contaminated_or_paused_part_is_shown_but_gets_no_position(tmp_path):
    make_zip(tmp_path / "runs" / "a.zip", run_doc("run-a", parts={
        "good": {"status": "done", "grade": {"status": "graded", "overall": 8.0}},
        "dirty": {"status": "done", "contaminated": True, "grade": {"status": "graded", "overall": 10.0}},
        "wait": {"status": "paused", "grade": None}}))
    run, _ = build_board.read_zip(tmp_path / "runs" / "a.zip")
    assert run["overall"] == pytest.approx(8.0) and run["complete"] is False
    com = section(build(tmp_path), "community")
    assert "run-a" in com and '<span class="pos">' not in com and "Not ranked" in com


def test_defect_types_are_counted(tmp_path):
    make_zip(tmp_path / "runs" / "a.zip", run_doc("run-a", parts={
        "p": {"status": "done", "grade": {"status": "graded", "overall": 5.0}},
        "q": {"status": "done", "grade": {"status": "graded", "overall": 5.0}}}),
        grading={"p": grade_doc("p", ["flat-detail", "wrong-size"], 5.0), "q": grade_doc("q", ["flat-detail"], 5.0)})
    run, _ = build_board.read_zip(tmp_path / "runs" / "a.zip")
    assert run["defects"] == [("flat-detail", 2), ("wrong-size", 1)]
    assert "flat-detail" in build(tmp_path)


# ------------------------------------------------------------------ hostile zips

def refused(tmp_path, name):
    page = build(tmp_path)
    not_shown = section(page, "not-shown")
    assert name in not_shown
    return not_shown


def test_zip_bomb_ratio_is_refused(tmp_path):
    make_zip(tmp_path / "runs" / "bomb.zip", extra={"grading/flange.json": b" " * 1_900_000 + b"{}"})
    assert "ratio" in refused(tmp_path, "bomb.zip").lower()


def test_too_many_members_is_refused(tmp_path):
    make_zip(tmp_path / "runs" / "many.zip", extra={f"jobs/f{i}.md": b"x" for i in range(501)})
    assert "too many" in refused(tmp_path, "many.zip").lower()


def test_dot_dot_name_is_refused(tmp_path):
    make_zip(tmp_path / "runs" / "dots.zip", extra={"../evil.json": b"{}"})
    assert "name" in refused(tmp_path, "dots.zip").lower()


def test_absolute_name_is_refused(tmp_path):
    make_zip(tmp_path / "runs" / "abs.zip", extra={"/etc/evil.json": b"{}"})
    make_zip(tmp_path / "runs" / "drive.zip", extra={"C:/evil.json": b"{}"})
    page = build(tmp_path)
    assert "abs.zip" in section(page, "not-shown") and "drive.zip" in section(page, "not-shown")


def test_backslash_name_is_refused(tmp_path):
    path = make_zip(tmp_path / "runs" / "slash.zip")
    with zipfile.ZipFile(path, "a") as z:
        info = zipfile.ZipInfo("x")
        info.filename = "jobs\\evil.md"                   # ZipInfo() itself turns backslashes into / on Windows
        z.writestr(info, b"x")
    assert "name" in refused(tmp_path, "slash.zip").lower()


def test_oversize_json_is_refused(tmp_path):
    big = run_doc("big-run")
    big["padding"] = "".join(chr(0x41 + (i * 7919) % 26) for i in range(2_200_000))
    make_zip(tmp_path / "runs" / "big.zip", big, compression=zipfile.ZIP_STORED)
    assert "2 mb" in refused(tmp_path, "big.zip").lower()


def test_member_and_total_size_limits(tmp_path, monkeypatch):
    make_zip(tmp_path / "runs" / "a.zip", extra={"flange/x.glb": bytes(range(256)) * 40},
             compression=zipfile.ZIP_STORED)
    monkeypatch.setattr(build_board, "MAX_MEMBER_BYTES", 5000)
    assert "too large" in refused(tmp_path, "a.zip").lower()
    monkeypatch.setattr(build_board, "MAX_MEMBER_BYTES", 10**9)
    monkeypatch.setattr(build_board, "MAX_TOTAL_BYTES", 5000)
    assert "in total" in refused(tmp_path, "a.zip").lower()


def test_not_a_zip_is_refused(tmp_path):
    (tmp_path / "runs").mkdir()
    (tmp_path / "runs" / "fake.zip").write_bytes(b"<script>alert(1)</script> not a zip")
    assert "not a zip" in refused(tmp_path, "fake.zip").lower()


def test_missing_run_json_is_refused(tmp_path):
    make_zip(tmp_path / "runs" / "norun.zip", run=False, grading={})
    assert "run.json" in refused(tmp_path, "norun.zip")


def test_broken_json_is_refused_and_the_build_goes_on(tmp_path):
    make_zip(tmp_path / "runs" / "broken.zip", run_text="{not json")
    make_zip(tmp_path / "runs" / "ok.zip", run_doc("ok-run"))
    page = build(tmp_path)
    assert "broken.zip" in section(page, "not-shown") and "ok-run" in section(page, "community")


def test_hostile_file_name_is_escaped(tmp_path):
    (tmp_path / "runs").mkdir()
    (tmp_path / "runs" / "a&b'.zip").write_bytes(b"nope")       # < and > cannot be in a Windows file name
    page = build(tmp_path)
    assert "a&amp;b&#x27;.zip" in section(page, "not-shown")


# ------------------------------------------------------------------ escaping and numbers

def test_html_payloads_come_out_escaped(tmp_path):
    payload = "<script>alert(1)</script>"
    make_zip(tmp_path / "runs" / "x.zip",
             run_doc(payload, model='<img src=x onerror="alert(2)">', parts={
                 "p": {"status": "done", "grade": {"status": "graded", "overall": 5.0}}}),
             grading={"p": grade_doc("p", ["<iframe src=//evil>"])})
    page = build(tmp_path)
    assert "<script" not in page.lower() and "<img" not in page.lower() and "<iframe" not in page.lower()
    assert "&lt;script&gt;" in page and "&lt;img src=x" in page and "&lt;iframe" in page


def test_long_strings_are_capped(tmp_path):
    make_zip(tmp_path / "runs" / "x.zip", run_doc("r" * 500, model="m" * 500))
    page = build(tmp_path)
    assert "r" * 81 not in page and "m" * 81 not in page and "r" * 77 in page


def test_non_finite_and_string_scores_show_a_dash(tmp_path):
    parts = {"p-a": {"status": "done", "minutes": "12", "grade": {"status": "graded", "overall": float("nan")}},
             "p-b": {"status": "done", "turns": float("inf"), "grade": {"status": "graded", "overall": float("inf")}},
             "p-c": {"status": "done", "grade": {"status": "graded", "overall": "9.5"}},
             "p-d": {"status": "done", "grade": {"status": "graded", "overall": 1e308 * 10}}}
    make_zip(tmp_path / "runs" / "x.zip", run_doc("weird-run", overall=float("nan"), parts=parts))
    run, reason = build_board.read_zip(tmp_path / "runs" / "x.zip")
    assert reason is None
    assert all(p["score"] is None for p in run["parts"]) and run["overall"] is None
    page = build(tmp_path)
    for pid in parts:
        assert re.search(rf'<tr><td>{pid}</td><td class="n">-</td>', page), pid
    low = page.lower()
    assert ">nan<" not in low and ">inf<" not in low and "9.5" not in page and ">12<" not in page


def test_empty_runs_folder_gives_a_valid_page(tmp_path, capsys):
    (tmp_path / "runs").mkdir()
    page = build(tmp_path)
    assert page.startswith("<!doctype html>") and page.rstrip().endswith("</html>")
    assert section(page, "verified") is not None and section(page, "community") is not None
    assert "<script" not in page.lower() and "http://" not in page and " src=" not in page.lower()
    # plain links load nothing; the only ones allowed are the page's own fixed sources
    allowed = {build_board.POSTMORTEM_URL} | {u for _, u in build_board.MODEL_RELEASES.values()}
    assert set(re.findall(r'href="([^"]+)"', page)) <= allowed
    out = capsys.readouterr().out
    assert "RESULT verified=0 community=0 scorecard_only=0 refused=0" in out


def test_result_line_counts(tmp_path, capsys):
    a = make_zip(tmp_path / "runs" / "a.zip", run_doc("run-a"))
    make_zip(tmp_path / "runs" / "b.zip", run_doc("run-b"))
    make_zip(tmp_path / "runs" / "c.zip", run_doc("run-c"), files=False)
    (tmp_path / "runs" / "d.zip").write_bytes(b"junk")
    build(tmp_path, [{"run_id": "run-a", "zip_sha256": sha(a)}])
    assert "RESULT verified=1 community=1 scorecard_only=1 refused=1" in capsys.readouterr().out


def test_page_has_no_forbidden_words():
    here = pathlib.Path(build_board.__file__).resolve().parent
    for f in [*here.glob("*.py"), *here.glob("*.md"), *here.glob("*.json"), *here.glob("tests/*.py")]:
        low = f.read_text(encoding="utf-8").lower()
        for word in ("mod" + "vision", "bench" + "3d", "\u2014"):
            assert word not in low, (f.name, word)


def test_the_bench_version_from_the_export_record_is_shown_and_escaped(tmp_path):
    rid = run_doc()["run_id"]
    record = {"run_id": rid, "made_by_ai": True, "files": [],
              "made_with": {"clayboard_version": "0.1.0<b>", "pack": "starter-v1", "pack_manifest_sha256": None}}
    make_zip(tmp_path / "runs" / "a.zip", export=False, extra={"EXPORT.json": json.dumps(record)})
    make_zip(tmp_path / "runs" / "b.zip", run=run_doc(run_id="2026-11-12-older-export"))   # no made_with: no label
    page = build(tmp_path)
    assert page.count("Clayboard 0.1.0&lt;b&gt;") == 1 and "0.1.0<b>" not in page


# ---------------------------------------------------------------- charts

def _two_models(tmp_path):
    for rid, model, a, b in (("run-a", "model-a", 7.0, 4.0), ("run-b", "model-b", 5.0, 6.0)):
        make_zip(tmp_path / "runs" / f"{rid}.zip", run_doc(rid, model=model, parts={
            "wheel": {"status": "done", "grade": {"status": "graded", "overall": a}},
            "hood": {"status": "done", "grade": {"status": "graded", "overall": b}}}))
    return section(build(tmp_path), "community")


def test_pack_chart_draws_one_bar_per_run_per_part(tmp_path):
    com = _two_models(tmp_path)
    assert com.count('<svg class="chart wide"') == 1 and com.count('<svg class="chart narrow"') == 1
    assert "model-a, wheel: 7.0 / 10" in com and "model-b, hood: 6.0 / 10" in com
    assert 'class="s1"' in com and 'class="s2"' in com           # colour follows the ranked run
    assert "overall 5.5" in com                                  # legend names each run with its overall


def test_charts_are_static_and_escaped(tmp_path):
    make_zip(tmp_path / "runs" / "x.zip", run_doc("run-x", model="<b>evil</b>", parts={
        "<i>p</i>": {"status": "done", "grade": {"status": "graded", "overall": 5.0}}}))
    page = build(tmp_path)
    assert "<script" not in page and "<b>evil" not in page and "<i>p</i>" not in page


def test_criteria_chart_averages_the_judge_scores(tmp_path):
    run = run_doc("run-c", parts={"a": {"status": "done", "grade": {"status": "graded", "overall": 6.0}},
                                  "b": {"status": "done", "grade": {"status": "graded", "overall": 4.0}}})
    grading = {p: {**grade_doc(p, overall=s), "result": {"status": "graded", "overall": s,
                                                          "scores": {"depth": s, "surface": s + 1, "junk": 9}}}
               for p, s in (("a", 6.0), ("b", 4.0))}
    make_zip(tmp_path / "runs" / "c.zip", run, grading=grading)
    com = section(build(tmp_path), "community")
    assert "Depth: 5.0 / 10" in com and "Surface: 6.0 / 10" in com and "junk" not in com
