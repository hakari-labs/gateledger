import xml.etree.ElementTree as ET

import pytest
from conftest import reply

from gateledger import Gate, GateBlocked, UnknownModelError
from gateledger.cli import main
from gateledger.report import render_html, render_svg, render_text, summarize


def run_with_repair_and_mismatch(make_pipe):
    pipe = make_pipe(
        reply("bad", inp=1_000_000, out=0),
        reply("good", inp=500_000, out=0),
        reply("sum", inp=1_000_000, out=0, served="claude-sonnet-5"),
    )

    @pipe.stage("answer", model="claude-opus-5-5")
    def answer(ctx, x):
        return ctx.llm.complete([{"role": "user", "content": x}]).text

    @pipe.stage("summary", model="claude-sonnet-5-5")
    def summary(ctx, x):
        return ctx.llm.complete([{"role": "user", "content": x}]).text

    pipe.gate("answer", Gate("is_good", check=lambda out, _: out == "good", on_fail="repair"))
    result = pipe.run("q")
    return pipe, summarize(pipe.ledger.read(result.run_id))


def test_理由別とステージ別の金額(make_pipe):
    _, run = run_with_repair_and_mismatch(make_pipe)
    # 初回 = Opus 入力 100 万 ($4) + Sonnet 5 入力 100 万 ($2)、直し = Opus 入力 50 万 ($2)
    assert run.cost_by_reason == pytest.approx({"initial": 6.0, "repair": 2.0})
    assert run.total_cost == pytest.approx(8.0)
    answer, summary = run.stages
    assert answer.cost_by_reason == pytest.approx({"initial": 4.0, "repair": 2.0})
    assert answer.attempts == 2
    assert [g.label for g in answer.gates] == ["pass (repaired)"]
    assert summary.mismatched and summary.served == ["claude-sonnet-5"]


def test_食い違いはレポートに出る(make_pipe):
    _, run = run_with_repair_and_mismatch(make_pipe)
    [c] = run.mismatches
    assert (c.stage, c.model_requested, c.model_served) == ("summary", "claude-sonnet-5-5", "claude-sonnet-5")
    text = render_text(run)
    assert "asked for claude-sonnet-5-5, claude-sonnet-5 answered" in text
    assert "pass (repaired)" in text and "repair" in text


def test_svgとhtmlを書き出せる(make_pipe, tmp_path):
    pipe, run = run_with_repair_and_mismatch(make_pipe)
    ET.fromstring(render_svg(run))  # 正しい XML であること
    assert "<svg" in render_html(run)
    svg, html = tmp_path / "out" / "r.svg", tmp_path / "out" / "r.html"
    assert main(["report", "--dir", str(pipe.ledger.root), "--svg", str(svg), "--html", str(html)]) == 0
    assert svg.exists() and html.exists()


def test_例のパイプラインが回る(tmp_path):
    import importlib.util
    from pathlib import Path

    path = Path(__file__).parent.parent / "examples" / "diagnose.py"
    spec = importlib.util.spec_from_file_location("diagnose", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.main(runs_dir=tmp_path / "runs", out_dir=tmp_path / "docs")
    assert (tmp_path / "docs" / "report.svg").exists()


def test_金額を出せない呼び出しは0円と書かない(make_pipe):
    pipe = make_pipe(reply(served="claude-imaginary-9"))

    @pipe.stage("a", model="claude-opus-5-5")
    def a(ctx, x):
        return ctx.llm.complete([{"role": "user", "content": x}]).text

    with pytest.raises(UnknownModelError):
        pipe.run("q")
    run = summarize(pipe.ledger.read(pipe.ledger.latest()))
    assert run.stages[0].cost is None
    text, svg = render_text(run), render_svg(run)
    assert "$0.0000" not in text and "$0.0000" not in svg
    assert ">?</text>" in svg  # ステージの金額も合計も「?」


def test_止まった実行は上の段に停止と止めたゲートが出る(make_pipe):
    pipe = make_pipe(reply("bad"))

    @pipe.stage("a", model="claude-haiku-5-5")
    def a(ctx, x):
        return ctx.llm.complete([{"role": "user", "content": x}]).text

    pipe.gate("a", Gate("is_good", check=lambda out, _: out == "good", on_fail="block"))
    with pytest.raises(GateBlocked):
        pipe.run("q")
    svg = render_svg(summarize(pipe.ledger.read(pipe.ledger.latest())))
    assert "Stopped" in svg and "stopped at a / is_good" in svg and "fail (stopped)" in svg


def test_やり直しの理由が小さく並んでも棒の下の名前は重ならない():
    import itertools
    import re

    from gateledger.report import _bar_labels, _text_w

    parts = {"initial": 0.93, "repair": 0.03, "rejudge": 0.02, "fallback": 0.02}
    svg = _bar_labels(32.0, 100, 736.0, parts, sum(parts.values()))
    items = re.findall(r'<text x="([\d.]+)"[^>]*>([^<]+)</text>', svg)
    assert len(items) == 4
    spans = [(float(x), float(x) + _text_w(t, 13, 0.62)) for x, t in items]
    for (_, end), (start, _) in itertools.pairwise(spans):
        assert end <= start  # 左から順に、前の名前の右端が次の左端より左にある
    assert spans[-1][1] <= 32.0 + 736.0  # 右端を越えない
