import json

import pytest
from conftest import reply

from gateledger import FakeProvider, Gate, GateBlocked, Judge, Ledger, Pipeline, Rubric, UnknownModelError
from gateledger.calibration import cohen_kappa
from gateledger.cli import main
from gateledger.records import CallRecord, GateRecord
from gateledger.report import render_html, render_svg, render_text, summarize

PASS = '{"verdict": "pass", "score": 0.9, "findings": []}'
FAIL = '{"verdict": "fail", "score": 0.2, "findings": [{"claim": "12 頁で交換", "reason": "引用に無い頁"}]}'
SONNET, HAIKU = "claude-sonnet-5-5", "claude-haiku-5-5"


@pytest.fixture
def rubric(tmp_path):
    path = tmp_path / "supported.md"
    path.write_text("各主張が、自分の引用だけで支えられていれば pass。", encoding="utf-8")
    return path


def build(tmp_path, prices, replies, rubric, *, on_fail="block", model=SONNET, view=None, allow_panel=False):
    """入力をそのまま出すステージに、採点役のゲートを 1 つ付けた Pipeline。台帳は tmp_path/runs で共有する。"""
    pipe = Pipeline(
        "t",
        ledger=Ledger(tmp_path / "runs"),
        prices=prices,
        llm=FakeProvider(replies),
        allow_panel_calibration=allow_panel,
    )

    @pipe.stage("answer")
    def answer(ctx, x):
        return x

    kwargs = {"view": view} if view else {}
    pipe.gate("answer", Gate("supported", check=Judge(rubric, model=model, **kwargs), on_fail=on_fail))
    return pipe


def records(pipe, kind, run_id=None):
    return [r for r in pipe.ledger.read(run_id or pipe.ledger.latest()) if isinstance(r, kind)]


def label_and_calibrate(tmp_path, prices, rubric, *, n, agree, model=SONNET, panel=False):
    """n 件を採点させ (半分 pass・半分 fail)、先頭の agree 件に同意したラベルで校正する (panel = モデルの合議のラベル)。"""
    replies = [reply(PASS if i % 2 else FAIL, inp=100, out=10, served=model) for i in range(n)]
    pipe = build(tmp_path, prices, replies, rubric, on_fail="record", model=model)
    rows = []
    for i in range(n):
        [gate] = pipe.run(f"回答 {i}").verdicts
        human = gate.verdict if i < agree else ("fail" if gate.verdict == "pass" else "pass")
        if panel:
            rows.append({"judged_fp": gate.judge.judged_fp, "label": human, "source": "model_panel"})
        else:
            rows.append({"judged_fp": gate.judge.judged_fp, "human": human})
    labels = tmp_path / "labels.jsonl"
    labels.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    return pipe.ledger.calibrate(Rubric.load(rubric).id, model, labels), labels


def test_校正していない採点役はblockのゲートでも止めずに記録だけする(tmp_path, prices, rubric):
    ran = []
    pipe = build(tmp_path, prices, [reply(FAIL)], rubric)

    @pipe.stage("next")
    def nxt(ctx, x):
        ran.append(x)
        return x

    result = pipe.run("回答")
    assert result.status == "ok" and ran == ["回答"]  # 次のステージへ進む
    [gate] = result.verdicts
    assert gate.verdict == "fail" and gate.on_fail == "block"
    assert gate.judge.calibration is None and not gate.judge.can_block
    assert gate.judge.advisory_reason.startswith("not calibrated")
    assert gate.findings == [{"claim": "12 頁で交換", "reason": "引用に無い頁"}]
    [call] = records(pipe, CallRecord)
    assert (call.gate, call.reason, call.model_requested) == ("supported", "initial", SONNET)


def test_頼んだモデルと応えたモデルの両方を判定に残す(tmp_path, prices, rubric):
    pipe = build(tmp_path, prices, [reply(PASS, served="claude-sonnet-5")], rubric)
    [gate] = pipe.run("回答").verdicts
    assert (gate.judge.model_requested, gate.judge.model_served) == (SONNET, "claude-sonnet-5")
    assert gate.judge.score == 0.9 and gate.judge.cost_usd > 0


def test_同じ見せた物と基準の版の判定は払わずに再利用しモデルは鍵に入れない(tmp_path, prices, rubric):
    first = build(tmp_path, prices, [reply(FAIL)], rubric, on_fail="record")
    first_id = first.run("回答").run_id
    again = build(tmp_path, prices, [], rubric, on_fail="record", model=HAIKU)  # 採点役を替えても
    result = again.run("回答")
    assert again.llm.requests == []  # 呼ばない
    [gate] = result.verdicts
    j = gate.judge
    assert (gate.verdict, j.reused_from, j.model_served, j.cost_usd) == ("fail", first_id, SONNET, 0.0)
    assert j.saved_usd == pytest.approx(records(first, GateRecord, first_id)[0].judge.cost_usd)
    run = summarize(again.ledger.read(result.run_id))
    assert "Reused judge verdicts: 1" in render_text(run)
    assert "reused (from run" in render_html(run)


def test_見せた物か基準が変われば採点し直す(tmp_path, prices, rubric):
    build(tmp_path, prices, [reply(PASS)], rubric, on_fail="record").run("回答")
    other = build(tmp_path, prices, [reply(PASS)], rubric, on_fail="record")
    other.run("別の回答")
    assert len(other.llm.requests) == 1
    rubric.write_text("基準を書き直した。", encoding="utf-8")
    changed = build(tmp_path, prices, [reply(PASS)], rubric, on_fail="record")
    [gate] = changed.run("回答").verdicts
    assert len(changed.llm.requests) == 1 and gate.judge.reused_from is None


def test_viewで根拠も見せると根拠が変われば採点し直す(tmp_path, prices, rubric):
    def view(out, inp):
        return {"answer": out["answer"], "evidence": out["evidence"]}

    pipe = build(tmp_path, prices, [reply(PASS), reply(PASS)], rubric, on_fail="record", view=view)
    pipe.run({"answer": "a", "evidence": ["p12"]})
    pipe.run({"answer": "a", "evidence": ["p13"]})
    assert len(pipe.llm.requests) == 2
    shown = pipe.llm.requests[0]
    assert shown["model"] == SONNET and "evidence" in shown["messages"][0]["content"]
    assert shown["system"] == rubric.read_text(encoding="utf-8")  # 基準は system に置く


def test_viewがNoneを返せば採点せず払わずに合格にする(tmp_path, prices, rubric):
    pipe = build(tmp_path, prices, [reply(FAIL)], rubric, view=lambda out, _: out.get("claim"))
    [empty] = pipe.run({}).verdicts
    assert empty.verdict == "pass" and empty.judge is None and pipe.llm.requests == []
    [graded] = pipe.run({"claim": "a"}).verdicts
    assert graded.verdict == "fail" and graded.judge is not None and len(pipe.llm.requests) == 1


def test_人のラベルでκを測り線を満たした採点役だけが止める(tmp_path, prices, rubric, capsys):
    cal, labels = label_and_calibrate(tmp_path, prices, rubric, n=100, agree=95)
    assert (cal.n, cal.agreement) == (100, 0.95)
    assert cal.kappa == pytest.approx(0.9) and cal.shortfall is None
    low, high = cal.kappa_ci
    assert low < cal.kappa < high
    assert cal.confusion["pass"]["pass"] + cal.confusion["fail"]["fail"] == 95

    pipe = build(tmp_path, prices, [reply(FAIL)], rubric)
    with pytest.raises(GateBlocked) as e:
        pipe.run("新しい回答")
    [gate] = records(pipe, GateRecord)
    assert gate.judge.can_block and gate.judge.calibration.kappa == pytest.approx(0.9)
    assert gate.judge.calibration.n == 100
    svg = render_svg(summarize(pipe.ledger.read(e.value.result.run_id)))
    assert "stopped at answer / supported" in svg

    capsys.readouterr()
    assert main(["calibrate", str(rubric), str(labels), "--model", SONNET, "--dir", str(tmp_path / "runs")]) == 0
    printed = capsys.readouterr().out
    assert "n 100  agreement 95%  κ 0.90 [" in printed and "May block (κ ≥ 0.6, ≥ 100 labels): yes" in printed


def test_モデルの合議のラベルだけの校正は既定では止める権限を与えない(tmp_path, prices, rubric, capsys):
    cal, labels = label_and_calibrate(tmp_path, prices, rubric, n=100, agree=95, panel=True)
    assert cal.source == "model_panel" and cal.shortfall is None  # 線は満たしている
    assert cal.block_reason().startswith("calibrated on model-panel labels only")

    pipe = build(tmp_path, prices, [reply(FAIL)], rubric)
    [gate] = pipe.run("新しい回答").verdicts
    assert not gate.judge.can_block and gate.judge.calibration.source == "model_panel"
    run = summarize(pipe.ledger.read(pipe.ledger.latest()))
    assert run.status == "ok" and "fail (panel labels only)" in render_svg(run)

    capsys.readouterr()
    assert main(["calibrate", str(rubric), str(labels), "--model", SONNET, "--dir", str(tmp_path / "runs")]) == 0
    printed = capsys.readouterr().out
    assert "Label source: model panel" in printed and "): no (calibrated on model-panel labels only" in printed


def test_allow_panel_calibrationを明示すると合議の校正でも止める(tmp_path, prices, rubric):
    label_and_calibrate(tmp_path, prices, rubric, n=100, agree=95, panel=True)
    pipe = build(tmp_path, prices, [reply(FAIL)], rubric, allow_panel=True)
    with pytest.raises(GateBlocked) as e:
        pipe.run("新しい回答")
    [gate] = records(pipe, GateRecord)
    assert gate.judge.can_block
    assert "model-panel labels" in render_text(summarize(pipe.ledger.read(e.value.result.run_id)))


def test_人のラベルと合議のラベルが混ざったファイルは校正しない(tmp_path, prices, rubric):
    _, labels = label_and_calibrate(tmp_path, prices, rubric, n=2, agree=2)
    rows = [json.loads(line) for line in labels.read_text(encoding="utf-8").splitlines()]
    rows[1] = {"judged_fp": rows[1]["judged_fp"], "label": "pass", "source": "model_panel"}
    labels.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    with pytest.raises(ValueError, match="混ざって"):
        Ledger(tmp_path / "runs").calibrate(Rubric.load(rubric).id, SONNET, labels)


@pytest.mark.parametrize(
    ("n", "agree", "why"), [(100, 70, "κ 0.40 is below 0.6"), (40, 40, "40 labels, fewer than 100")]
)
def test_κか件数が線に届かない採点役は止めない(tmp_path, prices, rubric, n, agree, why):
    cal, _ = label_and_calibrate(tmp_path, prices, rubric, n=n, agree=agree)
    assert cal.shortfall.startswith(why)
    pipe = build(tmp_path, prices, [reply(FAIL)], rubric)
    [gate] = pipe.run("新しい回答").verdicts
    assert not gate.judge.can_block and gate.judge.advisory_reason.startswith(why)
    run = summarize(pipe.ledger.read(pipe.ledger.latest()))
    assert run.status == "ok" and "fail (below the bar)" in render_svg(run)


def test_校正済みでも応えたモデルが違う判定は止める根拠に使わない(tmp_path, prices, rubric):
    label_and_calibrate(tmp_path, prices, rubric, n=100, agree=100, model="claude-sonnet-5")
    pipe = build(tmp_path, prices, [reply(FAIL, served="claude-sonnet-5")], rubric)  # Sonnet 5.5 を頼み 5 が応えた
    [gate] = pipe.run("新しい回答").verdicts
    assert gate.judge.calibration is not None  # 応えたモデルの校正はある
    assert gate.judge.advisory_reason.startswith("served model differs from the requested one")


def test_blockのゲートは参考の判定しか無ければ校正済みの採点役で採点し直す(tmp_path, prices, rubric):
    label_and_calibrate(tmp_path, prices, rubric, n=100, agree=100)  # Sonnet 5.5 は校正済み
    build(tmp_path, prices, [reply(FAIL)], rubric, on_fail="record", model=HAIKU).run("回答")  # Haiku は未校正
    pipe = build(tmp_path, prices, [reply(FAIL)], rubric)
    with pytest.raises(GateBlocked):
        pipe.run("回答")
    [call] = records(pipe, CallRecord)
    assert (call.reason, call.model_served) == ("rejudge", SONNET)


def test_blockのゲートでも頼む採点役が未校正なら参考の判定を再利用する(tmp_path, prices, rubric):
    build(tmp_path, prices, [reply(FAIL)], rubric, on_fail="record", model=HAIKU).run("回答")
    pipe = build(tmp_path, prices, [], rubric)  # Sonnet も未校正: 採点し直しても参考のまま
    [gate] = pipe.run("回答").verdicts
    assert pipe.llm.requests == [] and gate.judge.reused_from is not None


def test_機械的な点検を先に掛け落ちて止まれば採点役に払わない(tmp_path, prices, rubric):
    pipe = Pipeline("t", ledger=Ledger(tmp_path), prices=prices, llm=FakeProvider([]))

    @pipe.stage("answer")
    def answer(ctx, x):
        return x

    pipe.gate("answer", Gate("supported", check=Judge(rubric, model=SONNET), on_fail="record"))  # 先に足しても
    pipe.gate("answer", Gate("quotes_exist", check=lambda out, _: False, on_fail="block"))
    with pytest.raises(GateBlocked):
        pipe.run("回答")
    assert pipe.llm.requests == []
    assert [g.gate for g in records(pipe, GateRecord)] == ["quotes_exist"]


def test_採点役のモデルが料金表に無ければゲートを足す時点でエラー(tmp_path, prices, rubric):
    pipe = Pipeline("t", ledger=Ledger(tmp_path), prices=prices)
    pipe.stage("answer")(lambda ctx, x: x)
    with pytest.raises(UnknownModelError):
        pipe.gate("answer", Gate("supported", check=Judge(rubric, model="claude-imaginary-9"), on_fail="record"))


def test_読めない判定は払った記録を残してから止める(tmp_path, prices, rubric):
    pipe = build(tmp_path, prices, [reply("合格だと思います")], rubric)
    with pytest.raises(ValueError, match="判定として読めません"):
        pipe.run("回答")
    [call] = records(pipe, CallRecord)
    assert call.gate == "supported" and call.cost_usd > 0


def test_台帳に判定の無いラベルがあれば校正しない(tmp_path, prices, rubric):
    build(tmp_path, prices, [reply(PASS)], rubric, on_fail="record").run("回答")
    labels = tmp_path / "labels.jsonl"
    labels.write_text('{"judged_fp": "sha256:無い", "human": "pass"}\n', encoding="utf-8")
    with pytest.raises(LookupError, match="1 件のラベルに"):
        Ledger(tmp_path / "runs").calibrate(Rubric.load(rubric).id, SONNET, labels)


def test_κの値():
    pairs = [("pass", "pass")] * 20 + [("pass", "fail")] * 5 + [("fail", "pass")] * 10 + [("fail", "fail")] * 15
    assert cohen_kappa(pairs) == pytest.approx(0.4)  # 一致 0.7・偶然の一致 0.5
    assert cohen_kappa([("pass", "pass")] * 5) is None  # 全部同じ判定では出せない


def test_校正の命令は無いファイルをトレースバックでなく1行で返す(tmp_path, rubric, capsys):
    with pytest.raises(SystemExit) as stopped:
        main(["calibrate", str(rubric), str(tmp_path / "no_labels.jsonl"), "--model", SONNET, "--dir", str(tmp_path)])
    assert stopped.value.code == 2 and "no_labels.jsonl" in capsys.readouterr().err
