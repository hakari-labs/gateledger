"""Pipeline: ステージを順に呼び、各ステージの出力にゲートを掛けて分岐するだけの薄い物。

並列・途中からの再開・スケジュールは持たない (オーケストレーターは作らない)。
ゲートを飛ばす引数は無い。通さずに進める時は `waive(ステージ, ゲート, 理由)` を書き、記録に必ず残る。
ゲートは機械的な点検を先に、採点役を後に掛ける (足した順にかかわらず)。
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from .calibration import advisory_reason
from .gate import Gate, GateBlocked
from .judge import Judge
from .ledger import Ledger, RunWriter
from .prices import PriceTable, UnknownModelError, Usage
from .providers import Completion, Provider
from .records import (
    CalibrationRef,
    CallRecord,
    Finding,
    GateRecord,
    Judgment,
    Reason,
    StageRecord,
    Verdict,
    fingerprint,
)

StageFn = Callable[["StageContext", Any], Any]


@dataclass
class _Stage:
    name: str
    fn: StageFn
    model: str | None
    gates: list[Gate] = field(default_factory=list)
    waivers: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class RunResult:
    run_id: str
    status: str  # ok / blocked
    output: Any
    verdicts: list[GateRecord]
    cost: float  # USD。料金表で計算できた呼び出しの合計


class RecordedLLM:
    """`ctx.llm`。受け口を呼び、呼び出しを 1 件ずつ記録する薄い包み。"""

    def __init__(self, ctx: StageContext, provider: Provider) -> None:
        self._ctx = ctx
        self._provider = provider

    def complete(self, messages: list[dict[str, Any]], *, model: str | None = None, **kwargs: Any) -> Completion:
        model = model or self._ctx.model
        if model is None:
            raise ValueError(
                f"ステージ {self._ctx.stage!r} にモデルがありません。stage(model=...) か model= で渡してください"
            )
        self._ctx._prices.require(model)  # 料金表に無いモデルは、払う前にエラー
        started = time.perf_counter()
        completion = self._provider.complete(model, messages, **kwargs)
        self._ctx.record_call(
            model=model,
            served=completion.model_served,
            usage=completion.usage,
            latency_ms=_ms_since(started),
            stop_reason=completion.stop_reason,
        )
        if completion.stop_reason == "refusal":  # 記録を書いた後なので、払ったトークンは残る
            raise RuntimeError(
                f"ステージ {self._ctx.stage!r} の呼び出しが {completion.model_served} に断られました (stop_reason=refusal)。"
                "本文は空です。依頼文を見直すか、振り替え (fallbacks) のあるモデルを使ってください"
            )
        return completion


class StageContext:
    """ステージの関数が受け取る 1 つ目の引数。

    - `llm`: 記録つきで LLM を呼ぶ口
    - `record_call(...)`: 受け口を通さずに呼んだ LLM を手で記録する
    - `attempt` / `reason`: 1 回目は initial、ゲートの指摘でやり直す 2 回目は repair
    - `findings`: やり直しの時、落ちたゲートの指摘 ({"gate": 名前, "findings": [...]} の列)
    """

    def __init__(
        self,
        *,
        writer: RunWriter,
        prices: PriceTable,
        provider: Provider | None,
        stage: str,
        model: str | None,
        attempt: int,
        findings: list[dict[str, Any]],
    ) -> None:
        self._writer = writer
        self._prices = prices
        self._provider = provider
        self.run_id = writer.run_id
        self.stage = stage
        self.model = model
        self.attempt = attempt
        self.findings = findings
        self._gate: str | None = None  # 採点役の呼び出しの時だけ、ゲートの名前
        self._reason: Reason | None = None  # 採点のし直し (rejudge) の時だけ

    @property
    def reason(self) -> Reason:
        if self._reason is not None:
            return self._reason
        return "initial" if self.attempt == 1 else "repair"

    @property
    def llm(self) -> RecordedLLM:
        if self._provider is None:
            raise RuntimeError("Pipeline(llm=...) に受け口が渡されていません")
        return RecordedLLM(self, self._provider)

    def record_call(
        self,
        *,
        model: str,
        served: str,
        usage: Usage,
        latency_ms: int = 0,
        stop_reason: str | None = None,
        reason: Reason | None = None,
    ) -> CallRecord:
        """呼び出しを 1 件記録する。金額は応えたモデル (served) の単価で出す。

        応えたモデルが料金表に無い時は、金額を空 (None) にした記録を残してから UnknownModelError を投げる。
        """
        try:
            cost: float | None = self._prices.cost(served, usage)
        except UnknownModelError:
            cost = None
        record = CallRecord(
            run_id=self.run_id,
            stage=self.stage,
            attempt=self.attempt,
            reason=reason or self.reason,
            model_requested=model,
            model_served=served,
            usage=usage,
            cost_usd=cost,
            latency_ms=latency_ms,
            stop_reason=stop_reason,
            gate=self._gate,
        )
        self._writer.write(record)
        if cost is None:
            raise UnknownModelError(served, self._prices.as_of)
        return record


class Pipeline:
    def __init__(
        self,
        name: str,
        *,
        ledger: Ledger,
        prices: str | Path | PriceTable,
        llm: Provider | None = None,
        allow_panel_calibration: bool = False,
    ) -> None:
        self.name = name
        self.ledger = ledger
        # True の時だけ、モデルの合議のラベル (人のラベルでない) の校正でも採点役が止められる
        self.allow_panel_calibration = allow_panel_calibration
        self.prices = prices if isinstance(prices, PriceTable) else PriceTable.load(prices)
        self.llm = llm
        self._stages: dict[str, _Stage] = {}

    def stage(self, name: str, *, model: str | None = None) -> Callable[[StageFn], StageFn]:
        """ステージを足す飾り。モデルが料金表に無ければ、ここで (お金を使う前に) エラーにする。"""
        if name in self._stages:
            raise ValueError(f"ステージ {name!r} は既にあります")
        if model is not None:
            self.prices.require(model)

        def register(fn: StageFn) -> StageFn:
            self._stages[name] = _Stage(name, fn, model)
            return fn

        return register

    def gate(self, stage: str, gate: Gate) -> None:
        """ゲートを足す。採点役のモデルが料金表に無ければ、ここで (お金を使う前に) エラーにする。"""
        st = self._stage(stage)
        if any(g.name == gate.name for g in st.gates):
            raise ValueError(f"ステージ {stage!r} にゲート {gate.name!r} は既にあります")
        if isinstance(gate.check, Judge):
            self.prices.require(gate.check.model)
        st.gates.append(gate)
        st.gates.sort(key=lambda g: isinstance(g.check, Judge))  # 機械的な点検を先に (同じ種類の中は足した順)

    def waive(self, stage: str, gate: str, reason: str) -> None:
        """ゲートを 1 つ、理由つきで通さずに進める。実行のたびに waived として記録に残る。"""
        st = self._stage(stage)
        if not any(g.name == gate for g in st.gates):
            raise KeyError(f"ステージ {stage!r} にゲート {gate!r} がありません")
        if not reason.strip():
            raise ValueError("waive には理由が要ります")
        st.waivers[gate] = reason

    def run(self, input: Any) -> RunResult:
        writer = self.ledger.open_run(self.name, self.prices)
        verdicts: list[GateRecord] = []
        value = input
        try:
            for st in self._stages.values():
                value = self._run_stage(writer, st, value, verdicts)
        except GateBlocked as e:
            writer.end("blocked", error=str(e))
            e.result = RunResult(writer.run_id, "blocked", None, verdicts, writer.cost_usd)
            raise
        except Exception as e:
            writer.end("error", error=f"{type(e).__name__}: {e}")
            raise
        writer.end("ok")
        return RunResult(writer.run_id, "ok", value, verdicts, writer.cost_usd)

    def _stage(self, name: str) -> _Stage:
        try:
            return self._stages[name]
        except KeyError:
            raise KeyError(f"ステージ {name!r} がありません") from None

    def _run_stage(self, writer: RunWriter, st: _Stage, stage_input: Any, verdicts: list[GateRecord]) -> Any:
        output = self._attempt(writer, st, stage_input, attempt=1, findings=[])
        failed = self._check(writer, st, output, stage_input, 1, verdicts)
        to_repair = [{"gate": g.name, "findings": f} for g, f in failed if g.on_fail == "repair"]
        if to_repair:
            output = self._attempt(writer, st, stage_input, attempt=2, findings=to_repair)
            self._check(writer, st, output, stage_input, 2, verdicts)  # 残った指摘は記録して進む
        return output

    def _context(
        self, writer: RunWriter, st: _Stage, model: str | None, attempt: int, findings: list[dict[str, Any]]
    ) -> StageContext:
        return StageContext(
            writer=writer,
            prices=self.prices,
            provider=self.llm,
            stage=st.name,
            model=model,
            attempt=attempt,
            findings=findings,
        )

    def _attempt(
        self, writer: RunWriter, st: _Stage, stage_input: Any, attempt: int, findings: list[dict[str, Any]]
    ) -> Any:
        ctx = self._context(writer, st, st.model, attempt, findings)
        started = time.perf_counter()
        input_fp = fingerprint(stage_input)

        def stage_record(output_fp: str | None, status: Literal["ok", "error"]) -> StageRecord:
            return StageRecord(
                run_id=writer.run_id,
                stage=st.name,
                attempt=attempt,
                model=st.model,
                input_fp=input_fp,
                output_fp=output_fp,
                latency_ms=_ms_since(started),
                status=status,
            )

        try:
            output = st.fn(ctx, stage_input)
        except Exception:
            writer.write(stage_record(None, "error"))
            raise
        writer.write(stage_record(fingerprint(output), "ok"))
        return output

    def _check(
        self, writer: RunWriter, st: _Stage, output: Any, stage_input: Any, attempt: int, verdicts: list[GateRecord]
    ) -> list[tuple[Gate, list[Finding]]]:
        """ゲートを機械的な点検・採点役の順に掛ける。block が止める権限つきで落ちたら、その場で止める。

        落ちて止めなかったゲート (repair・record・止める権限の無い採点役の block) を返す。
        """
        artifact_fp = fingerprint(output)
        failed: list[tuple[Gate, list[Finding]]] = []
        for g in st.gates:
            waive_reason = st.waivers.get(g.name)
            findings: list[Finding] = []
            verdict: Verdict = "waived"
            judgment: Judgment | None = None
            if waive_reason is None:
                if isinstance(g.check, Judge):
                    ok, findings, judgment = self._judge(writer, st, g, g.check, output, stage_input, attempt)
                else:
                    ok, findings = g.evaluate(output, stage_input)
                verdict = "pass" if ok else "fail"
            record = GateRecord(
                run_id=writer.run_id,
                stage=st.name,
                gate=g.name,
                on_fail=g.on_fail,
                attempt=attempt,
                artifact_fp=artifact_fp,
                verdict=verdict,
                findings=findings,
                waive_reason=waive_reason,
                judge=judgment,
            )
            writer.write(record)
            verdicts.append(record)
            if record.verdict == "fail":
                if g.on_fail == "block" and (judgment is None or judgment.can_block):
                    raise GateBlocked(st.name, g.name, record.findings)
                failed.append((g, record.findings))
        return failed

    def _judge(
        self, writer: RunWriter, st: _Stage, g: Gate, judge: Judge, output: Any, stage_input: Any, attempt: int
    ) -> tuple[bool, list[Finding], Judgment | None]:
        """採点役のゲートを評価する。同じ見せた物と基準の版の判定があれば、払わずに再利用する。

        - view が None を返したら、見せる物が無い (主張が無い回答など)。採点せず (払わず) 合格にし、判定は残さない。

        - 止める根拠に使える判定 (校正済み・頼んだモデルが応えた) を先に選ぶ。
        - block のゲートで、前の判定が参考扱いしか無く、頼むモデルが校正済みなら、採点し直す (rejudge)。
          頼むモデルも校正していなければ、採点し直しても参考扱いのままなので、前の判定を使う。
        """
        rubric = judge.rubric.id
        shown = judge.view(output, stage_input)
        if shown is None:
            return True, [], None
        judged_fp = fingerprint(shown)

        def why_advisory(requested: str, served: str) -> str | None:
            cal = self.ledger.calibration(rubric, served)
            return advisory_reason(cal, requested, served, self.allow_panel_calibration)

        def snapshot(served: str) -> CalibrationRef | None:
            cal = self.ledger.calibration(rubric, served)
            return cal.ref() if cal else None

        past = [r for r in self.ledger.judgments(rubric, judged_fp=judged_fp) if r.judge is not None]
        usable = [r for r in past if r.judge and why_advisory(r.judge.model_requested, r.judge.model_served) is None]
        source = usable[0] if usable else (past[0] if past else None)
        wants_authority = g.on_fail == "block" and why_advisory(judge.model, judge.model) is None
        if source is not None and source.judge is not None and (usable or not wants_authority):
            j = source.judge
            reused = j.model_copy(
                update={
                    "cost_usd": 0.0,
                    "reused_from": source.run_id,
                    "saved_usd": j.cost_usd,
                    "calibration": snapshot(j.model_served),
                    "advisory_reason": why_advisory(j.model_requested, j.model_served),
                }
            )
            return source.verdict == "pass", list(source.findings), reused

        ctx = self._context(writer, st, judge.model, attempt, [])
        ctx._gate = g.name
        if source is not None:
            ctx._reason = "rejudge"
        completion = ctx.llm.complete(judge.messages(shown), system=judge.rubric.text)
        reply = judge.parse(completion.text, completion.model_served)
        served = completion.model_served
        judgment = Judgment(
            rubric=rubric,
            judged_fp=judged_fp,
            model_requested=judge.model,
            model_served=served,
            score=reply.score,
            cost_usd=self.prices.cost(served, completion.usage),
            calibration=snapshot(served),
            advisory_reason=why_advisory(judge.model, served),
        )
        return reply.verdict == "pass", list(reply.findings), judgment


def _ms_since(started: float) -> int:
    return round((time.perf_counter() - started) * 1000)
