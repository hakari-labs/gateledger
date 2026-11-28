import json
from datetime import UTC, datetime, timedelta

import pytest
from conftest import reply

from gateledger import FakeProvider, Gate, Judge, Ledger, Pipeline, watch
from gateledger.cli import main
from gateledger.watch import holm, render_watch

OPUS, SONNET = "claude-opus-5-5", "claude-sonnet-5-5"
PASS = '{"verdict": "pass", "score": 0.9, "findings": []}'
FAIL = '{"verdict": "fail", "score": 0.1, "findings": ["not in the quote"]}'


def make_runs(ledger, prices, texts, *, served=None, inp=1_000, with_gate=True):
    """1 つの応答につき 1 実行。ステージ answer は応答をそのまま返し、ゲート is_good は "good" だけを通す。"""
    pipe = Pipeline(
        "p", ledger=ledger, prices=prices, llm=FakeProvider([reply(t, inp=inp, served=served) for t in texts])
    )

    @pipe.stage("answer", model=OPUS)
    def answer(ctx, x):
        return ctx.llm.complete([{"role": "user", "content": x}]).text

    if with_gate:
        pipe.gate("answer", Gate("is_good", check=lambda out, _: out == "good", on_fail="record"))
    return [ledger.read(pipe.run(f"q{i}").run_id) for i in range(len(texts))]


def shift(report, metric, subject):
    return next(s for s in report.shifts if (s.metric, s.subject) == (metric, subject))


def test_同じ振る舞いの揺れでは鳴らない(tmp_path, prices):
    base = make_runs(Ledger(tmp_path / "a"), prices, ["good"] * 8 + ["bad"] * 2)
    cur = make_runs(Ledger(tmp_path / "b"), prices, ["good"] * 7 + ["bad"] * 3)

    report = watch(base, cur)

    assert not report.suspect
    s = shift(report, "gate_fail_rate", "answer/is_good")
    assert (s.baseline.value, s.current.value, s.baseline.den) == (0.2, 0.3, 10)
    assert s.p > 0.5 and not s.flagged
    assert s.ci[0] < 0 < s.ci[1]
    assert all(x.subject != "answer" for x in report.shifts)  # 金額はどの実行も同じなので検定しない


def test_ゲートの不合格が揃って増えると鳴る(tmp_path, prices):
    base = make_runs(Ledger(tmp_path / "a"), prices, ["good"] * 10)
    cur = make_runs(Ledger(tmp_path / "b"), prices, ["bad"] * 10)

    report = watch(base, cur)

    assert report.suspect and not report.changes
    [s] = report.flagged
    assert (s.metric, s.subject, s.diff) == ("gate_fail_rate", "answer/is_good", 1.0)
    assert s.p_holm < 0.001
    assert "!  gate fail rate answer/is_good" in render_watch(report)


def test_件数が少なければ大きな差でも言わない(tmp_path, prices):
    base = make_runs(Ledger(tmp_path / "a"), prices, ["good"] * 3)
    cur = make_runs(Ledger(tmp_path / "b"), prices, ["bad"] * 3)

    report = watch(base, cur)

    s = shift(report, "gate_fail_rate", "answer/is_good")
    assert s.diff == 1.0 and s.p > 0.05 and not report.suspect  # 3 対 3 の入れ替えは 20 通りしかない


def test_応えたモデルが替わると検定なしで疑う(tmp_path, prices):
    base = make_runs(Ledger(tmp_path / "a"), prices, ["good"] * 5)
    cur = make_runs(Ledger(tmp_path / "b"), prices, ["good"] * 5, served=SONNET)

    report = watch(base, cur)

    assert report.suspect
    [c] = report.changes
    assert (c.kind, c.subject) == ("new_model", "stage answer")
    assert f"{SONNET} answered in 5 of 5 runs (before: {OPUS})" == c.detail


def test_金額が下がっても上がっても鳴る(tmp_path, prices):
    base = make_runs(Ledger(tmp_path / "a"), prices, ["good"] * 10, inp=1_000_000)
    cur = make_runs(Ledger(tmp_path / "b"), prices, ["good"] * 10, inp=100_000)

    s = shift(watch(base, cur), "cost_per_run", "answer")

    assert s.flagged and s.diff == pytest.approx(-3.6)  # Opus 入力 100 万 = $4 → 10 万 = $0.4
    assert s.ci[1] < 0


def test_ゲートが無くなると事実の変化として出る(tmp_path, prices):
    base = make_runs(Ledger(tmp_path / "a"), prices, ["good"] * 3)
    cur = make_runs(Ledger(tmp_path / "b"), prices, ["good"] * 3, with_gate=False)

    report = watch(base, cur)

    assert [(c.kind, c.subject) for c in report.changes] == [("disappeared", "gate answer/is_good")]


def test_採点役は基準ごとにまとめ_採点しなかった枠は数えない(tmp_path, prices):
    rubric = tmp_path / "supported.md"
    rubric.write_text("pass when the quote supports the claim.", encoding="utf-8")

    def runs(name, verdicts):
        replies = [reply(v, inp=100, out=10, served=SONNET) for v in verdicts]
        pipe = Pipeline("p", ledger=Ledger(tmp_path / name), prices=prices, llm=FakeProvider(replies))

        @pipe.stage("answer")
        def answer(ctx, x):
            return x

        pipe.gate("answer", Gate("claim_1", check=Judge(rubric, model=SONNET), on_fail="record"))
        empty = Judge(rubric, model=SONNET, view=lambda out, _: None)  # 2 つ目の主張が無い回答の空きの枠
        pipe.gate("answer", Gate("claim_2", check=empty, on_fail="record"))
        return [pipe.ledger.read(pipe.run(f"answer {name} {i}").run_id) for i in range(len(verdicts))]

    report = watch(runs("a", [PASS] * 10), runs("b", [FAIL] * 10))

    [s] = [x for x in report.shifts if x.metric == "judge_fail_rate"]
    assert (s.baseline.den, s.current.den, s.diff, s.flagged) == (10, 10, 1.0, True)
    assert s.subject.startswith("supported@")
    assert all(x.subject != "answer/claim_2" for x in report.shifts + report.untested)


def test_holmの補正():
    assert holm([0.01, 0.04, 0.03]) == pytest.approx([0.03, 0.06, 0.06])


def _age(ledger, records, days):
    """記録の時刻を days 日前にずらす (期間で選ぶ試しのため)。"""
    for run in records:
        path = ledger.path(run[0].run_id)
        rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        ts = (datetime.now(UTC) - timedelta(days=days)).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        path.write_text("".join(json.dumps(r | {"ts": ts}) + "\n" for r in rows), encoding="utf-8")


def test_watchコマンドは期間で選び_疑いがあれば1で終わる(tmp_path, prices, capsys):
    ledger = Ledger(tmp_path / "runs")
    _age(ledger, make_runs(ledger, prices, ["good"] * 10), days=3)
    make_runs(ledger, prices, ["bad"] * 10)

    assert main(["watch", "--dir", str(ledger.root), "--window", "1d", "--baseline", "14d"]) == 1
    out = capsys.readouterr().out
    assert "baseline 10 runs  current 10 runs" in out and "degradation suspected" in out


def test_watchコマンドは変わらなければ0で_基準が空なら止まる(tmp_path, prices):
    ledger = Ledger(tmp_path / "runs")
    _age(ledger, make_runs(ledger, prices, ["good"] * 4), days=3)
    make_runs(ledger, prices, ["good"] * 4)

    assert main(["watch", "--dir", str(ledger.root)]) == 0
    with pytest.raises(SystemExit) as e:
        main(["watch", "--dir", str(ledger.root), "--baseline", "1d"])  # 3 日前の実行は基準の期間の外
    assert e.value.code == 2
