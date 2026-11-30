"""Launch week vs later: model age per run, and the plain verdict that refuses to call a difference on few runs."""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import build_board  # noqa: E402
from test_build_board import build, make_zip, run_doc, section  # noqa: E402


def one(score):
    return {"p": {"status": "done", "grade": {"status": "graded", "overall": score}}}


def test_model_age_from_release_table():
    assert build_board.model_age("claude-fable-5-2", "2026-11-12") == 3
    assert build_board.model_age("claude-fable-5-2", "2026-11-29") == 20
    assert build_board.model_age("unknown-model", "2026-11-29") is None
    assert build_board.model_age("claude-fable-5-2", None) is None
    assert build_board.model_age("claude-fable-5-2", "2026-11-01") is None      # before release: not trusted


def test_every_known_release_has_a_date_and_a_source():
    for model, (day, url) in build_board.MODEL_RELEASES.items():
        assert build_board.DATE.fullmatch(day), model
        assert url.startswith("https://"), model


def test_few_runs_never_call_a_difference():
    v = build_board.launch_verdict([9.0], [2.0, 2.0])
    assert v.startswith("Too few runs to tell") and "1 in launch week, 2 later" in v


def test_noise_is_not_a_difference():
    assert build_board.launch_verdict([6.0, 4.0, 5.0], [5.5, 4.5, 4.8]).startswith("No clear difference")


def test_a_clear_drop_is_reported_without_a_cause():
    v = build_board.launch_verdict([8.0, 8.2, 7.9], [5.0, 5.1, 4.9])
    assert v.startswith("Later runs score") and "lower" in v and "do not say why" in v


def test_section_shows_age_and_launch_week_runs(tmp_path):
    make_zip(tmp_path / "runs" / "a.zip", run_doc("run-early", model="claude-fable-5-2", parts=one(7.0),
                                                  started="2026-11-10T10:00:00+00:00"))
    make_zip(tmp_path / "runs" / "b.zip", run_doc("run-late", model="claude-fable-5-2", parts=one(5.0),
                                                  started="2026-11-29T10:00:00+00:00"))
    make_zip(tmp_path / "runs" / "c.zip", run_doc("run-x", model="mystery", parts=one(5.0)))
    page = build(tmp_path)
    lw = section(page, "launch-week")
    assert "Runs in a model&#x27;s first 7 days" in lw or "Runs in a model's first 7 days" in lw
    assert "1 days after release" in lw
    assert "Too few runs to tell: 1 in launch week, 1 later" in lw
    assert "runs have no known model release date" in lw
    com = section(page, "community")
    assert "launch week" in com and "20 days old" in com and "age unknown" in com
    assert "<script" not in page
