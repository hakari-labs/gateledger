"""受領記録の形。1 回の実行は、ここにある記録を 1 行 1 件で並べた JSONL になる。

記録の種類:
- run_start / run_end: 実行の始まりと終わり (終わりの状態は ok / blocked / error)
- call: LLM の呼び出し 1 件 (頼んだモデル・応えたモデル・トークン・金額・理由)
- stage: ステージの 1 回の試行 (入力と出力の指紋)
- gate: ゲートの判定 1 件 (pass / fail / waived)。採点役のゲートは `judge` に採点役の判定を持つ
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
# rejudge = 前の判定が参考扱いで止める根拠に使えず、校正済みの採点役で採点し直した。
# fallback (別のモデルへの振り替え) の記録はまだ書かない (README の「まだ入っていない物」)。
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
    gate: str | None = None  # 採点役の呼び出しの時、そのゲートの名前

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


class CalibrationRef(BaseModel):
    """判定を使った時点の校正 (採点役とラベルの一致)。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kappa: float | None  # None は κ を出せない (どちらかが全部同じ判定)
    n: int  # 突き合わせたラベルの件数
    at: str  # 校正した時刻
    source: Literal["human", "model_panel"] = "human"  # ラベルの出どころ (人か、別のモデルの合議か)


class Judgment(BaseModel):
    """採点役の判定。再利用の鍵は (rubric, judged_fp) で、モデルは鍵に入れず記録だけにする。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    rubric: str  # 基準の名前と版 (例 "supported@3f9a1c2e4b7d")
    judged_fp: str  # 採点役に見せた物の指紋
    model_requested: str
    model_served: str
    score: float | None = None
    cost_usd: float | None = None  # この判定に払った金額。再利用した時は 0
    reused_from: str | None = None  # 再利用した時、元の判定の run_id
    saved_usd: float | None = None  # 再利用で払わずに済んだ金額 (元の判定の金額)
    calibration: CalibrationRef | None  # None は校正していない
    advisory_reason: str | None  # 止める根拠に使えない理由。None なら block のゲートで止められる

    @property
    def can_block(self) -> bool:
        return self.advisory_reason is None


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
    judge: Judgment | None = None  # 採点役のゲートだけが持つ


class RunEnd(_Record):
    type: Literal["run_end"] = "run_end"
    status: Literal["ok", "blocked", "error"]
    error: str | None = None


Record = Annotated[RunStart | CallRecord | StageRecord | GateRecord | RunEnd, Field(discriminator="type")]
record_adapter: TypeAdapter[Record] = TypeAdapter(Record)
