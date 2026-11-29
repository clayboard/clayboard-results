"""What a crafted zip must not be able to do: take the page down, or lift itself in the ranking.
Each test is one finding of the second reader (2026-11-14)."""
import json
import os
import random
import tracemalloc
import zipfile

import pytest

import build_board
from test_build_board import build, grade_doc, make_zip, run_doc, section, sha


def graded(overall, **more):
    return {"status": "done", "grade": {"status": "graded", "overall": overall}, **more}


def read(tmp_path, name="a.zip"):
    return build_board.read_zip(tmp_path / "runs" / name)


# ---- 1: memory -------------------------------------------------------------------------------------------------

def test_many_grading_files_full_of_brackets_cannot_eat_memory(tmp_path):
    rnd = random.Random(1)
    blob = ("[" + "".join(rnd.choice(("[],", "{},")) for _ in range(600_000)) + "1]").encode()
    assert len(blob) < build_board.MAX_JSON_BYTES
    make_zip(tmp_path / "runs" / "a.zip", extra={f"grading/x{i}.json": blob for i in range(40)})
    tracemalloc.start()
    run, reason = read(tmp_path)
    peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    assert run is None and "too much JSON" in reason
    assert peak < 300 * 1024 * 1024                    # 40 kept documents were several gigabytes before


def test_too_many_grading_files_are_refused(tmp_path):
    make_zip(tmp_path / "runs" / "a.zip", extra={f"grading/x{i}.json": b"{}" for i in range(101)})
    assert "too many grading files" in read(tmp_path)[1]


# ---- 2: a score needs its files ---------------------------------------------------------------------------------

def test_a_score_with_an_empty_or_unrelated_model_file_does_not_count(tmp_path):
    doc = run_doc("claim", parts={"p": graded(10)})
    make_zip(tmp_path / "runs" / "a.zip", doc, grading={}, files=False, extra={"x.glb": b""})
    make_zip(tmp_path / "runs" / "b.zip", run_doc("other-part", parts={"p": graded(10)}), grading={}, files=False,
             extra={"q/part.glb": b"glTF"})
    for name in ("a.zip", "b.zip"):
        run, reason = read(tmp_path, name)
        assert reason is None and run["overall"] is None and run["complete"] is False
        assert run["parts"][0]["score"] is None and "without its files" in run["parts"][0]["status"]
    assert '<span class="pos">' not in section(build(tmp_path), "community")


def test_a_score_that_its_grading_file_does_not_give_does_not_count(tmp_path):
    make_zip(tmp_path / "runs" / "a.zip", run_doc("lift", parts={"p": graded(10)}),
             grading={"p": grade_doc("p", overall=3.0)})
    make_zip(tmp_path / "runs" / "b.zip", run_doc("none", parts={"p": graded(10)}), grading={})
    for name in ("a.zip", "b.zip"):
        assert read(tmp_path, name)[0]["overall"] is None


def test_an_honest_export_still_counts(tmp_path):
    make_zip(tmp_path / "runs" / "a.zip", run_doc("fine", parts={"p": graded(7.5), "q": graded(6.5)}))
    run, _ = read(tmp_path)
    assert run["overall"] == 7.0 and run["complete"] is True


# ---- 3: no dropping of bad parts --------------------------------------------------------------------------------

def test_a_failed_part_counts_zero_whatever_else_it_claims(tmp_path):
    parts = {"good": graded(10)}
    for i, status in enumerate(("failed: cap", "Failed: crash", "  failed")):
        parts[f"bad{i}"] = {"status": status, "contaminated": True, "resume": True, "grade": None}
    make_zip(tmp_path / "runs" / "a.zip", run_doc("picker", parts=parts))
    run, _ = read(tmp_path)
    assert run["overall"] == 2.5 and run["complete"] is True          # (10 + 0 + 0 + 0) / 4


@pytest.mark.parametrize("dodge", [{"status": "done", "contaminated": True, "grade": None},
                                   {"status": "done", "resume": True, "grade": None},
                                   {"status": "paused", "grade": None},
                                   {"status": "done", "grade": {"status": "pending"}}])
def test_a_part_without_a_score_takes_the_run_out_of_the_ranking(tmp_path, dodge):
    make_zip(tmp_path / "runs" / "a.zip", run_doc("picker", parts={"good": graded(10), "skipped": dodge}))
    make_zip(tmp_path / "runs" / "b.zip", run_doc("honest", parts={"good": graded(4), "other": graded(4)}))
    com = section(build(tmp_path), "community")
    assert com.count('<span class="pos">') == 1 and com.index("honest") < com.index("picker")


# ---- 4: packs are never mixed -----------------------------------------------------------------------------------

def test_each_exam_pack_is_its_own_ranking(tmp_path):
    make_zip(tmp_path / "runs" / "a.zip", run_doc("real-low", parts={"p": graded(4)}, exam_version="starter-v1"))
    make_zip(tmp_path / "runs" / "b.zip", run_doc("real-high", parts={"p": graded(6)}, exam_version="starter-v1"))
    make_zip(tmp_path / "runs" / "c.zip", run_doc("made-up", parts={"p": graded(10)}, exam_version="easy-v9"))
    com = section(build(tmp_path), "community")
    assert com.count('<span class="pos">1</span>') == 2 and com.count('<span class="pos">2</span>') == 1
    assert "Pack: starter-v1" in com and "Pack: easy-v9" in com
    assert com.index("real-high") < com.index("real-low")


# ---- 5: one run id, one file ------------------------------------------------------------------------------------

def test_a_community_zip_cannot_reuse_a_verified_run_id(tmp_path):
    good = make_zip(tmp_path / "runs" / "z-real.zip", run_doc("run-a", parts={"p": graded(3)}))
    make_zip(tmp_path / "runs" / "a-fake.zip", run_doc("run-a", parts={"p": graded(9.9)}))
    make_zip(tmp_path / "runs" / "b-fake.zip", run_doc("RUN-A", parts={"p": graded(9.8)}))     # another spelling
    page = build(tmp_path, [{"run_id": "run-a", "zip_sha256": sha(good)}])
    assert "run-a" in section(page, "verified") and "No runs yet" in section(page, "community")
    gone = section(page, "not-shown")
    assert "a-fake.zip" in gone and "b-fake.zip" in gone and "already used by z-real.zip" in gone


def test_the_same_file_twice_is_one_card(tmp_path):
    good = make_zip(tmp_path / "runs" / "a.zip", run_doc("run-a"))
    (tmp_path / "runs" / "copy.zip").write_bytes(good.read_bytes())
    page = build(tmp_path, [{"run_id": "run-a", "zip_sha256": sha(good)}])
    assert section(page, "verified").count("<details class=\"run\">") == 1 and "the same file as a.zip" in section(page, "not-shown")


# ---- 6, 7: links and huge entry counts --------------------------------------------------------------------------

def test_a_link_in_the_runs_folder_is_not_followed(tmp_path):
    target = make_zip(tmp_path / "elsewhere" / "secret.zip", run_doc("secret-run"))
    (tmp_path / "runs").mkdir()
    try:
        os.symlink(target, tmp_path / "runs" / "link.zip")
    except OSError:
        pytest.skip("this PC may not make links")
    page = build(tmp_path)
    assert "secret-run" not in page and "a link, not a file" in section(page, "not-shown")


def test_the_entry_count_is_checked_before_the_zip_is_opened(tmp_path, monkeypatch):
    path = tmp_path / "runs" / "many.zip"
    path.parent.mkdir()
    with zipfile.ZipFile(path, "w") as z:
        for i in range(3000):
            z.writestr(f"f{i}", b"")
    opened = []
    real = zipfile.ZipFile
    monkeypatch.setattr(build_board.zipfile, "ZipFile", lambda *a, **k: opened.append(1) or real(*a, **k))
    run, reason = build_board.read_zip(path)
    assert run is None and "too many files" in reason and opened == []


# ---- 9, 10, 11 --------------------------------------------------------------------------------------------------

def test_scores_that_show_the_same_get_the_same_position(tmp_path):
    make_zip(tmp_path / "runs" / "a.zip", run_doc("run-a", parts={"p": graded(7.04)}))
    make_zip(tmp_path / "runs" / "b.zip", run_doc("run-b", parts={"p": graded(6.96)}))
    com = section(build(tmp_path), "community")
    assert com.count('<span class="pos">1</span>') == 2


def test_stacking_marks_are_dropped_and_accents_kept(tmp_path):
    assert build_board.text("A" + chr(0x301) * 79) == chr(0xC1)          # composed A-acute, nothing stacked on it
    assert build_board.text("cafe" + chr(0x301)) == "caf" + chr(0xE9)
    assert build_board.text("x" * 5_000_000) == "x" * 77 + "..."


def test_the_same_zips_give_the_same_page_byte_for_byte(tmp_path):
    for name, rid in (("B.zip", "run-b"), ("a.zip", "run-a"), ("c.zip", "run-c")):
        make_zip(tmp_path / "runs" / name, run_doc(rid, parts={"p": graded(5)}))
    (tmp_path / "runs" / "junk.zip").write_bytes(b"not a zip")
    first = build(tmp_path)
    assert build(tmp_path) == first
    com = section(first, "community")
    assert com.index("run-a") < com.index("run-b") < com.index("run-c")       # equal scores: by run id


# ---- wrong types everywhere: handled, and now tested ------------------------------------------------------------

@pytest.mark.parametrize("run", [[], "x", 5, None, {"run_id": "r", "parts": []}, {"run_id": "r", "parts": {"p": []}},
                                 {"run_id": "r", "parts": {"p": {"grade": [], "status": 5, "hygiene": "x"}}},
                                 {"run_id": "r", "parts": {"p": graded(True)}}])
def test_wrong_types_never_stop_the_page(tmp_path, run):
    path = tmp_path / "runs" / "a.zip"
    path.parent.mkdir(parents=True)
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("run.json", json.dumps(run))
        z.writestr("EXPORT.json", json.dumps({"run_id": "r", "made_with": "text", "files": 5}))
        z.writestr("grading/p.json", json.dumps({"calls": [5, {"defects": [1, None, {}]}], "result": []}))
    assert "Clayboard results" in build(tmp_path)
