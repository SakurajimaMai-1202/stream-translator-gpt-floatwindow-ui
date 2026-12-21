import importlib.util
import json
from pathlib import Path
import subprocess
import sys

import pytest


SCRIPT = Path(__file__).resolve().parents[2] / "tools" / "semantic_replay_eval.py"
MODULE_SPEC = importlib.util.spec_from_file_location("semantic_replay_eval", SCRIPT)
replay = importlib.util.module_from_spec(MODULE_SPEC)
sys.modules[MODULE_SPEC.name] = replay
MODULE_SPEC.loader.exec_module(replay)


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
    return path


def test_segments_jsonl(tmp_path):
    rows = [
        dict(start=1, end=2, final_translation="還剩兩隊", assembled_japanese="あと二部隊だよ",
             segment_id="a", latency=dict(total_latency_ms=250)),
        dict(start=2, end=3, assembled_japanese="あと二部隊だよ", state="provisional",
             latency=dict(subtitle_delivered_at=3.5)),
        dict(start=3, end=4, normalized_asr="あと二部隊だよ"),
    ]
    path = tmp_path / "segments.jsonl"
    path.write_text("\n".join(json.dumps(row, ensure_ascii=False) for row in rows),
                    encoding="utf-8")
    first, second, third = replay.load_subtitle_events(path)
    assert first == replay.SubtitleEvent(1, 2, "還剩兩隊", "あと二部隊だよ", 2.25,
                                         segment_id="a")
    assert (second.text, second.state, second.delivered_at) == ("あと二部隊だよ", "provisional", 3.5)
    assert (third.text, third.delivered_at) == ("あと二部隊だよ", 4)
    point = replay.SemanticPoint("asr", 3, 4, required_all=["あと二部隊"])
    assert replay.evaluate_points([point], [third], text_field="original")["summary"]["correct"] == 1


def test_benchmark_json(tmp_path):
    path = write_json(tmp_path / "subtitle.data", {"transcripts": [
        dict(timestamp="01:02:03,125 --> 01:02:04,500", text="あと二部隊だよ", trace_id="a"),
        dict(start=4, end=5.25, text="還剩兩隊", trace_id="b"),
    ]})
    assert replay.load_subtitle_events(path) == [
        replay.SubtitleEvent(3723.125, 3724.5, "あと二部隊だよ", "あと二部隊だよ", segment_id="a"),
        replay.SubtitleEvent(4, 5.25, "還剩兩隊", "還剩兩隊", segment_id="b"),
    ]


@pytest.mark.parametrize(("bom", "encoding"), [
    (b"", "utf-8-sig"), (b"\xff\xfe", "utf-16-le"), (b"\xfe\xff", "utf-16-be"),
])
def test_srt(tmp_path, bom, encoding):
    path = tmp_path / "subtitle.SRT"
    path.write_bytes(bom + (
        "1\r\n00:00:01,1 -> 00:00:02,25\r\nあと二部隊だよ\r\n還剩兩隊\r\n\r\n \t\r\n"
        "2\r\n00:00:03,000 → 00:00:04,000\r\n第二名\r\n"
    ).encode(encoding))
    events = replay.load_subtitle_events(path)
    assert events == replay.load_subtitle_events(path, "srt")
    assert events == [
        replay.SubtitleEvent(1.1, 2.25, "あと二部隊だよ\n還剩兩隊", "あと二部隊だよ\n還剩兩隊",
                             segment_id="1"),
        replay.SubtitleEvent(3, 4, "第二名", "第二名", segment_id="2"),
    ]
    point = replay.SemanticPoint("cue", 3, 4, required_any=["第二名"])
    assert replay.evaluate_points([point], events, text_field="original")["summary"]["correct"] == 1


def test_spec_jsonl(tmp_path):
    path = tmp_path / "points.jsonl"
    path.write_text(
        '{"id":"a","audio_start":0,"audio_end":1,"source":"あと二部隊だよ","required_all":["二部隊"]}\n\n'
        '{"id":"b","audio_start":2,"audio_end":3,"meaning":"還剩兩隊","required_any":["兩隊"]}\n',
        encoding="utf-8",
    )
    first, second = replay.load_semantic_points(path)
    assert first == replay.SemanticPoint("a", 0, 1, source="あと二部隊だよ", required_all=["二部隊"])
    assert second == replay.SemanticPoint("b", 2, 3, meaning="還剩兩隊", required_any=["兩隊"])
    assert first.required_all is not second.required_all


def test_empty_matchers(tmp_path):
    data = dict(id="empty-point", audio_start=0, audio_end=1, forbidden_any=["wrong"])
    path = write_json(tmp_path / "points.json", [data])
    with pytest.raises(ValueError, match="empty-point"):
        replay.load_semantic_points(path)
    point = replay.SemanticPoint(**data)
    for events in ([], [replay.SubtitleEvent(0, 1, "readable")]):
        with pytest.raises(ValueError, match="empty-point"):
            replay.evaluate_points([point], events)


@pytest.mark.parametrize(("text", "expected"), [
    ("還剩兩隊", "correct"),
    ("還剩2隊", "correct"),
    ("還剩三隊", "partial"),
    ("兩隊", "partial"),
    ("還剩兩隊，第二名", "wrong"),
    ("第一名", "wrong"),
    (" \n ", "missed"),
])
def test_scoring(text, expected):
    point = replay.SemanticPoint("a", 1, 2, required_all=["還剩", "隊"],
                                 required_any=["re:[兩2]隊"], forbidden_any=["第二名"])
    report = replay.evaluate_points([point], [replay.SubtitleEvent(1, 2, text)])
    assert report["points"][0]["status"] == expected
    assert report["summary"][expected] == 1


def test_delivery_order_and_provisional():
    point = replay.SemanticPoint("a", 10, 11, required_all=["re:還剩\n兩隊"],
                                 forbidden_any=["第二名"])
    events = [
        replay.SubtitleEvent(10.5, 11, "兩隊", delivered_at=11.5),
        replay.SubtitleEvent(10, 10.5, "還剩", delivered_at=12),
        replay.SubtitleEvent(10, 10.5, "還剩\n兩隊", delivered_at=10.5, state="provisional"),
        replay.SubtitleEvent(10, 11, "第二名", state="cancelled"),
    ]
    result = replay.evaluate_points([point], events)["points"][0]
    assert result["status"] == "correct"
    assert result["final_latency_s"] == 2
    assert result["after_speech_latency_s"] == 1
    assert result["first_readable_latency_s"] == 0.5

    draft_only = replay.evaluate_points([point], events[2:])["points"][0]
    assert draft_only["status"] == "missed"
    assert draft_only["final_latency_s"] is None
    assert draft_only["first_readable_latency_s"] == 0.5


def test_windows_tags_and_latency_stats():
    points = [
        replay.SemanticPoint(str(start), start, start + 1, required_all=["あと二部隊"],
                             tags=["gaming", "gaming"])
        for start in (10, 20, 30)
    ]
    events = [
        replay.SubtitleEvent(9, 9.5, "", "あと二部隊だよ", delivered_at=11),
        replay.SubtitleEvent(23.5, 24, "", "あと二部隊だよ"),
        replay.SubtitleEvent(33.51, 34, "", "あと二部隊だよ"),
    ]
    summary = replay.evaluate_points(points, events, text_field="original")["summary"]
    assert summary["accuracy_rate"] == pytest.approx(2 / 3)
    assert summary["missed_rate"] == pytest.approx(1 / 3)
    assert summary["by_tag"]["gaming"] == dict(
        total=3, correct=2, partial=0, wrong=0, missed=1, accuracy_rate=2 / 3,
    )
    assert summary["final_latency_s"] == pytest.approx(dict(mean=2.5, p50=2.5, p95=3.85))
    assert summary["after_speech_latency_s"] == pytest.approx(dict(mean=1.5, p50=1.5, p95=2.85))
    assert summary["first_readable_latency_s"] == summary["final_latency_s"]


def test_empty_reports():
    report = replay.evaluate_points([], [])
    assert report["summary"]["accuracy_rate"] == 0
    assert report["summary"]["final_latency_s"] == dict(mean=None, p50=None, p95=None)
    assert replay.compare_runs(report, report)["mean_final_latency_delta_s"] is None


def test_compare_runs():
    points = [replay.SemanticPoint(str(i), i * 10, i * 10 + 1, required_any=["還剩兩隊"])
              for i in range(5)]

    def evaluate(delays):
        events = [replay.SubtitleEvent(i * 10, i * 10 + 1, "還剩兩隊",
                                       delivered_at=i * 10 + delay)
                  for i, delay in delays.items()]
        return replay.evaluate_points(points, events)

    baseline = evaluate({0: 5, 1: 1, 2: 1, 3: 2})
    candidate = evaluate({0: 1, 1: 2, 2: 1, 4: 7})
    assert replay.compare_runs(baseline, candidate) == dict(
        delta=dict(correct=0, partial=0, wrong=0, missed=0, accuracy_rate=0),
        shared_correct_count=3, mean_final_latency_delta_s=-1, earlier_count=1,
        later_count=1, regressions=["3"], improvements=["4"],
    )


def test_cli_eval_and_compare(tmp_path):
    spec = write_json(tmp_path / "points.json", [
        dict(id="a", audio_start=1, audio_end=2, required_all=["還剩兩隊"]),
    ])
    subtitles = tmp_path / "subtitles.srt"
    subtitles.write_text("1\n00:00:01,000 --> 00:00:02,000\n還剩兩隊\n", encoding="utf-8")
    report = tmp_path / "nested" / "reports" / "report.json"
    diff = tmp_path / "diff.json"

    def cli(*args):
        return subprocess.run([sys.executable, str(SCRIPT), *map(str, args)],
                              check=True, capture_output=True, text=True).stdout

    assert "1 correct" in cli("eval", "--spec", spec, "--input", subtitles,
                              "--format", "srt", "--out", report)
    assert "還剩兩隊".encode("utf-8") in report.read_bytes()
    assert "1 shared correct" in cli("compare", "--baseline", report, "--candidate",
                                     report, "--out", diff)
    assert json.loads(diff.read_text(encoding="utf-8"))["mean_final_latency_delta_s"] == 0


def test_cli_text_field_and_padding(tmp_path):
    spec = write_json(tmp_path / "points.json", [
        dict(id="before", audio_start=3, audio_end=4, required_all=["original before"]),
        dict(id="after", audio_start=3, audio_end=4, required_all=["original after"]),
    ])
    subtitles = tmp_path / "segments.jsonl"
    rows = [
        dict(start=1, end=2, final_translation="translated", normalized_asr="original before"),
        dict(start=7, end=8, final_translation="translated", normalized_asr="original after"),
    ]
    subtitles.write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "eval", "--spec", str(spec), "--input", str(subtitles),
         "--text-field", "original", "--pad-before", "1", "--pad-after", "3"],
        check=True, capture_output=True, text=True,
    )
    assert "2 correct" in result.stdout


@pytest.mark.parametrize("input_bytes", [None, b"1\ninvalid timing\ntext", b"\xff"])
def test_cli_input_errors(tmp_path, input_bytes):
    spec = write_json(tmp_path / "points.json", [
        dict(id="a", audio_start=1, audio_end=2, required_all=["text"]),
    ])
    subtitles = tmp_path / "subtitles.srt"
    if input_bytes is not None:
        subtitles.write_bytes(input_bytes)
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "eval", "--spec", str(spec), "--input", str(subtitles)],
        capture_output=True, text=True,
    )
    assert result.returncode == 2
    assert result.stdout == ""
    assert result.stderr.startswith("error: ")
    assert "Traceback" not in result.stderr
