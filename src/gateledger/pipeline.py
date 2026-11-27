"""Pipeline: ステージを順に呼び、各ステージの出力にゲートを掛けて分岐するだけの薄い物。

並列・途中からの再開・スケジュールは持たない (オーケストレーターは作らない)。
ゲートを飛ばす引数は無い。通さずに進める時は `waive(ステージ, ゲート, 理由)` を書き、記録に必ず残る。
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from .gate import Gate, GateBlocked
from .ledger import Ledger, RunWriter
from .prices import PriceTable, UnknownModelError, Usage
from .providers import Completion, Provider
from .records import CallRecord, Finding, GateRecord, Reason, StageRecord, Verdict, fingerprint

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

    @property
    def reason(self) -> Reason:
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
    ) -> None:
        self.name = name
        self.ledger = ledger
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
        st = self._stage(stage)
        if any(g.name == gate.name for g in st.gates):
            raise ValueError(f"ステージ {stage!r} にゲート {gate.name!r} は既にあります")
        st.gates.append(gate)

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

    def _attempt(
        self, writer: RunWriter, st: _Stage, stage_input: Any, attempt: int, findings: list[dict[str, Any]]
    ) -> Any:
        ctx = StageContext(
            writer=writer,
            prices=self.prices,
            provider=self.llm,
            stage=st.name,
            model=st.model,
            attempt=attempt,
            findings=findings,
        )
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
        """ゲートを登録した順に掛ける。block が落ちたらその場で止める。落ちた repair / record を返す。"""
        artifact_fp = fingerprint(output)
        failed: list[tuple[Gate, list[Finding]]] = []
        for g in st.gates:
            waive_reason = st.waivers.get(g.name)
            findings: list[Finding] = []
            verdict: Verdict = "waived"
            if waive_reason is None:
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
            )
            writer.write(record)
            verdicts.append(record)
            if record.verdict == "fail":
                if g.on_fail == "block":
                    raise GateBlocked(st.name, g.name, record.findings)
                failed.append((g, record.findings))
        return failed


def _ms_since(started: float) -> int:
    return round((time.perf_counter() - started) * 1000)
