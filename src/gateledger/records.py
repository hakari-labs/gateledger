"""受領記録の形。1 回の実行は、ここにある記録を 1 行 1 件で並べた JSONL になる。

記録の種類:
- run_start / run_end: 実行の始まりと終わり (終わりの状態は ok / blocked / error)
- call: LLM の呼び出し 1 件 (頼んだモデル・応えたモデル・トークン・金額・理由)
- stage: ステージの 1 回の試行 (入力と出力の指紋)
- gate: ゲートの判定 1 件 (pass / fail / waived)
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from .prices import Usage

# なぜこの呼び出しをしたか。全部の呼び出しに付ける。
# rejudge (採点のし直し) と fallback (別のモデルへの振り替え) は Judge と同じ週に使い始める。
Reason = Literal["initial", "repair", "rejudge", "fallback"]
REASONS: tuple[Reason, ...] = ("initial", "repair", "rejudge", "fallback")

OnFail = Literal["block", "repair", "record"]
Verdict = Literal["pass", "fail", "waived"]
Finding = str | dict[str, Any]


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _jsonable(obj: Any) -> Any:
    if isinstance(obj, BaseModel):
        return obj.model_dump(mode="json")
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return dataclasses.asdict(obj)
    if isinstance(obj, (set, frozenset)):
        return sorted(obj)
    raise TypeError(f"指紋を取れない型です: {type(obj).__name__} (JSON にできる値か pydantic のモデルを返してください)")


def fingerprint(obj: Any) -> str:
    """正規化した JSON (キーを並べ替え・空白なし) の SHA-256。"""
    text = json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=_jsonable)
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    run_id: str
    ts: str = Field(default_factory=now)


class RunStart(_Record):
    type: Literal["run_start"] = "run_start"
    pipeline: str
    prices: str  # 料金表の as_of
    version: str


class CallRecord(_Record):
    type: Literal["call"] = "call"
    stage: str
    attempt: int
    reason: Reason
    model_requested: str
    model_served: str
    usage: Usage
    cost_usd: float | None  # None は料金表に無いモデル。0 円とは書かない
    latency_ms: int
    stop_reason: str | None = None

    @property
    def mismatch(self) -> bool:
        return self.model_requested != self.model_served


class StageRecord(_Record):
    type: Literal["stage"] = "stage"
    stage: str
    attempt: int
    model: str | None
    input_fp: str
    output_fp: str | None  # 例外で終わった試行は None
    latency_ms: int
    status: Literal["ok", "error"]


class GateRecord(_Record):
    type: Literal["gate"] = "gate"
    stage: str
    gate: str
    on_fail: OnFail
    attempt: int
    artifact_fp: str
    verdict: Verdict
    findings: list[Finding] = []
    waive_reason: str | None = None


class RunEnd(_Record):
    type: Literal["run_end"] = "run_end"
    status: Literal["ok", "blocked", "error"]
    error: str | None = None


Record = Annotated[RunStart | CallRecord | StageRecord | GateRecord | RunEnd, Field(discriminator="type")]
record_adapter: TypeAdapter[Record] = TypeAdapter(Record)
