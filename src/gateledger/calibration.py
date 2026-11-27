"""校正: 採点役の判定と人のラベルの一致を測り、止める権限 (block) を与えるかを決める。

決まり (README の「採点役に止める権限を与える線」):
- 基準の版 × 応えたモデル の組ごとに、人のラベルとの Cohen の κ を測る。
- κ が MIN_KAPPA 以上、かつ件数が MIN_LABELS 以上の組の判定だけが、block のゲートで止められる。
- 応えたモデルが頼んだモデルと違う判定は、校正があっても止める根拠に使わない。
- 線は引数で下げられない (飛ばす引数を作らないのと同じ理由)。
- ラベルの出どころ (source) を校正に残す。人のラベル (human) でなく、別のモデルの合議で作ったラベル (model_panel・silver)
  だけで校正した採点役には、既定では止める権限を与えない (人との一致を測っていないため)。使う人が
  Pipeline(allow_panel_calibration=True) を明示した時だけ、合議の校正でも止められる。
"""

from __future__ import annotations

import random
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from .records import CalibrationRef, now

MIN_KAPPA = 0.6  # Landis & Koch の「かなりの一致 (0.61〜0.80)」の下の端
MIN_LABELS = 100  # 100 件で κ の 95% 区間が約 ±0.14 (一致率 0.85・偶然の一致 0.5 の時)

Label = Literal["pass", "fail"]
Source = Literal["human", "model_panel"]  # ラベルを付けたのが人か、別のモデルの合議か
_LABELS: tuple[Label, ...] = ("pass", "fail")


class Calibration(BaseModel):
    """1 回の校正の結果。台帳の calibration/calibrations.jsonl に 1 行ずつ追記する。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    type: Literal["calibration"] = "calibration"
    ts: str = Field(default_factory=now)
    rubric: str
    model: str  # 応えたモデル
    n: int
    agreement: float  # 一致率
    kappa: float | None  # None はどちらかが全部同じ判定で、κ を出せない
    kappa_ci: tuple[float, float] | None  # 95% 区間 (ラベルの単位で引き直すブートストラップ)
    confusion: dict[str, dict[str, int]]  # 人の判定 → 採点役の判定 → 件数
    labels_fp: str  # 使ったラベルの指紋
    source: Source = "human"  # ラベルの出どころ (前の版の記録には無いので既定は human)

    @property
    def shortfall(self) -> str | None:
        """止める権限の線に届かない理由。届いていれば None。"""
        if self.kappa is None:
            return f"κ cannot be computed ({self.n} labels; one side gave the same verdict every time)"
        if self.kappa < MIN_KAPPA:
            return f"κ {self.kappa:.2f} is below {MIN_KAPPA} ({self.n} labels)"
        if self.n < MIN_LABELS:
            return f"{self.n} labels, fewer than {MIN_LABELS} (κ {self.kappa:.2f})"
        return None

    def block_reason(self, allow_panel: bool = False) -> str | None:
        """止める根拠に使えない理由。合議のラベルだけの校正は、allow_panel を明示した時だけ線の判定へ進む。"""
        if self.source == "model_panel" and not allow_panel:
            return "calibrated on model-panel labels only (agreement with people not measured; allow_panel_calibration=True accepts it)"
        return self.shortfall

    def ref(self) -> CalibrationRef:
        return CalibrationRef(kappa=self.kappa, n=self.n, at=self.ts, source=self.source)


def cohen_kappa(pairs: list[tuple[Label, Label]]) -> float | None:
    """(採点役, 人) の組の列から Cohen の κ。偶然の一致が 1 になる (片方が全部同じ) 時は None。"""
    n = len(pairs)
    if n == 0:
        return None
    observed = sum(a == b for a, b in pairs) / n
    expected = sum((sum(a == lab for a, _ in pairs) / n) * (sum(b == lab for _, b in pairs) / n) for lab in _LABELS)
    if expected >= 1:
        return None
    return (observed - expected) / (1 - expected)


def _kappa_ci(pairs: list[tuple[Label, Label]], rounds: int = 2000) -> tuple[float, float] | None:
    rng = random.Random(0)  # 同じラベルなら同じ区間
    values = []
    for _ in range(rounds):
        k = cohen_kappa([pairs[rng.randrange(len(pairs))] for _ in pairs])
        if k is not None:
            values.append(k)
    if len(values) < rounds // 2:  # 引き直しの半分以上で κ が出ない時は、区間を出さない
        return None
    values.sort()
    return values[int(0.025 * len(values))], values[int(0.975 * len(values)) - 1]


def measure(
    rubric: str, model: str, pairs: list[tuple[Label, Label]], labels_fp: str, source: Source = "human"
) -> Calibration:
    """(採点役の判定, ラベル) の組から校正の結果を作る。"""
    if not pairs:
        raise ValueError("ラベルが 0 件です")
    confusion: dict[str, dict[str, int]] = {
        h: {j: sum(1 for a, b in pairs if (b, a) == (h, j)) for j in _LABELS} for h in _LABELS
    }
    return Calibration(
        rubric=rubric,
        model=model,
        n=len(pairs),
        agreement=sum(a == b for a, b in pairs) / len(pairs),
        kappa=cohen_kappa(pairs),
        kappa_ci=_kappa_ci(pairs),
        confusion=confusion,
        labels_fp=labels_fp,
        source=source,
    )


def advisory_reason(
    calibration: Calibration | None, requested: str, served: str, allow_panel: bool = False
) -> str | None:
    """判定を止める根拠に使えない理由。使えるなら None。"""
    if served != requested:
        return f"served model differs from the requested one ({requested} requested, {served} answered)"
    if calibration is None:
        return "not calibrated (agreement with human labels not measured)"
    return calibration.block_reason(allow_panel)
