import time

import pytest
from conftest import reply

from gateledger import FakeReply, Gate, GateBlocked, UnknownModelError, Usage
from gateledger.records import CallRecord, GateRecord, RunEnd, StageRecord, fingerprint


def records_of(pipe, kind):
    return [r for r in pipe.ledger.read(pipe.ledger.latest()) if isinstance(r, kind)]


def test_blockのゲートが落ちると止まり記録が残る(make_pipe):
    pipe = make_pipe(reply("bad"))
    ran = []

    @pipe.stage("a", model="claude-haiku-5-5")
    def a(ctx, x):
        return ctx.llm.complete([{"role": "user", "content": x}]).text

    @pipe.stage("b")
    def b(ctx, x):
        ran.append(x)
        return x

    pipe.gate("a", Gate("is_good", check=lambda out, _: ["悪い出力"] if out == "bad" else [], on_fail="block"))
    with pytest.raises(GateBlocked) as e:
        pipe.run("q")
    assert ran == []  # 次のステージへ流れない
    assert e.value.result.status == "blocked"
    assert e.value.result.cost > 0
    [gate] = records_of(pipe, GateRecord)
    assert (gate.verdict, gate.findings, gate.on_fail) == ("fail", ["悪い出力"], "block")
    assert gate.artifact_fp == fingerprint("bad")
    assert records_of(pipe, RunEnd)[0].status == "blocked"


def test_repairは指摘を渡して1回だけやり直す(make_pipe):
    pipe = make_pipe(reply("bad"), reply("good"))
    seen = []

    @pipe.stage("a", model="claude-opus-5-5")
    def a(ctx, x):
        seen.append((ctx.attempt, ctx.reason, ctx.findings))
        return ctx.llm.complete([{"role": "user", "content": x}]).text

    pipe.gate("a", Gate("is_good", check=lambda out, _: out == "good", on_fail="repair"))
    result = pipe.run("q")

    assert result.output == "good"
    assert seen == [(1, "initial", []), (2, "repair", [{"gate": "is_good", "findings": []}])]
    assert [c.reason for c in records_of(pipe, CallRecord)] == ["initial", "repair"]
    assert [g.verdict for g in records_of(pipe, GateRecord)] == ["fail", "pass"]
    assert [s.attempt for s in records_of(pipe, StageRecord)] == [1, 2]


def test_repairで直らなければ記録して進む(make_pipe):
    pipe = make_pipe(reply("bad"), reply("bad"))

    @pipe.stage("a", model="claude-opus-5-5")
    def a(ctx, x):
        return ctx.llm.complete([{"role": "user", "content": x}]).text

    pipe.gate("a", Gate("is_good", check=lambda out, _: out == "good", on_fail="repair"))
    result = pipe.run("q")
    assert result.status == "ok" and result.output == "bad"
    assert [g.verdict for g in result.verdicts] == ["fail", "fail"]


def test_recordは記録だけして進む(make_pipe):
    pipe = make_pipe(reply("bad"))

    @pipe.stage("a", model="claude-opus-5-5")
    def a(ctx, x):
        return ctx.llm.complete([{"role": "user", "content": x}]).text

    pipe.gate("a", Gate("is_good", check=lambda out, _: out == "good", on_fail="record"))
    result = pipe.run("q")
    assert result.status == "ok"
    assert len(records_of(pipe, CallRecord)) == 1  # やり直さない


def test_waiveは理由が要り記録に残る(make_pipe):
    pipe = make_pipe()

    @pipe.stage("a")
    def a(ctx, x):
        return x

    pipe.gate("a", Gate("g", check=lambda out, _: False, on_fail="block"))
    with pytest.raises(ValueError):
        pipe.waive("a", "g", "  ")
    pipe.waive("a", "g", "辞書がまだ無い")
    result = pipe.run("q")
    [gate] = result.verdicts
    assert (gate.verdict, gate.waive_reason) == ("waived", "辞書がまだ無い")


def test_落ちた時の扱いは3つだけ():
    with pytest.raises(ValueError):
        Gate("g", check=lambda out, _: True, on_fail="skip")


def test_頼んだモデルと応えたモデルの食い違いを記録し応えたモデルの単価で計算する(make_pipe, prices):
    pipe = make_pipe(reply(inp=1_000_000, out=0, served="claude-sonnet-5"))

    @pipe.stage("a", model="claude-sonnet-5-5")
    def a(ctx, x):
        return ctx.llm.complete([{"role": "user", "content": x}]).text

    pipe.run("q")
    [call] = records_of(pipe, CallRecord)
    assert (call.model_requested, call.model_served, call.mismatch) == ("claude-sonnet-5-5", "claude-sonnet-5", True)
    assert call.cost_usd == pytest.approx(prices.models["claude-sonnet-5"].input)


def test_手で記録した呼び出しも同じ形で残る(make_pipe):
    from gateledger import Usage

    pipe = make_pipe()

    @pipe.stage("a")
    def a(ctx, x):
        ctx.record_call(model="claude-haiku-5-5", served="claude-haiku-5-5", usage=Usage(input=10, output=5))
        return x

    pipe.run("q")
    [call] = records_of(pipe, CallRecord)
    assert call.reason == "initial" and call.cost_usd > 0


def test_ステージの例外は記録してから投げ直す(make_pipe):
    pipe = make_pipe()

    @pipe.stage("a")
    def a(ctx, x):
        raise RuntimeError("壊れた")

    with pytest.raises(RuntimeError):
        pipe.run("q")
    [stage] = records_of(pipe, StageRecord)
    assert stage.status == "error" and stage.output_fp is None
    assert "壊れた" in records_of(pipe, RunEnd)[0].error


def test_指紋はキーの順に依らない():
    assert fingerprint({"a": 1, "b": [1, 2]}) == fingerprint({"b": [1, 2], "a": 1})
    assert fingerprint({"a": 1}) != fingerprint({"a": 2})


@pytest.mark.parametrize("bad", ["出典に無い引用", {"quote": "x"}, None])
def test_ゲートがboolでも列でもない物を返すと原因の分かるエラー(make_pipe, bad):
    pipe = make_pipe()

    @pipe.stage("a")
    def a(ctx, x):
        return x

    pipe.gate("a", Gate("g", check=lambda out, _: bad, on_fail="record"))
    with pytest.raises(TypeError, match="'g' の check は bool か指摘の list"):
        pipe.run("q")


def test_断られた応答は記録してから止める(make_pipe):
    pipe = make_pipe(FakeReply("", Usage(input=100, output=0), stop_reason="refusal"))

    @pipe.stage("a", model="claude-haiku-5-5")
    def a(ctx, x):
        return ctx.llm.complete([{"role": "user", "content": x}]).text

    with pytest.raises(RuntimeError, match="refusal"):
        pipe.run("q")
    [call] = records_of(pipe, CallRecord)
    assert call.stop_reason == "refusal" and call.cost_usd > 0  # 払った分は残る


def test_呼び出しの時に渡したモデルも払う前に料金表で確かめる(make_pipe):
    pipe = make_pipe(reply())

    @pipe.stage("a", model="claude-haiku-5-5")
    def a(ctx, x):
        return ctx.llm.complete([{"role": "user", "content": x}], model="claude-imaginary-9").text

    with pytest.raises(UnknownModelError):
        pipe.run("q")
    assert pipe.llm.requests == []  # 受け口は呼ばれていない
    assert records_of(pipe, CallRecord) == []


def test_続けて始めた実行はlatestが後の方を返す(make_pipe):
    pipe = make_pipe()

    @pipe.stage("a")
    def a(ctx, x):
        return x

    first = pipe.run("q").run_id
    time.sleep(0.002)
    second = pipe.run("q").run_id
    assert pipe.ledger.runs() == [first, second] and pipe.ledger.latest() == second
