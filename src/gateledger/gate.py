"""ゲート: ステージの出力に掛ける点検。

点検は 2 種類:
- 機械的な点検 (LLM を使わず、同じ入力に必ず同じ結果を返す照合)。関数は `check(output, stage_input)` の形で
  呼ばれ、次のどちらかを返す。
  - bool: True で合格
  - 指摘の列 (文字列か dict): 空なら合格。指摘は記録に残り、repair の時はステージへ渡る
- 採点役 (`Judge`)。Pipeline が LLM を呼んで評価し、判定を記録する (judge.py)
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, get_args

from .judge import Judge
from .records import Finding, OnFail

Check = Callable[[Any, Any], bool | Sequence[Finding]]


@dataclass(frozen=True)
class Gate:
    """落ちた時の扱い `on_fail` は省略できない。

    - block: 止める (GateBlocked を投げる)。採点役のゲートは、止める権限のある判定の時だけ止め、
      ほかは記録だけして進む (calibration.py)
    - repair: 指摘を渡してステージを 1 回だけやり直し、残れば記録して進む
    - record: 記録だけして進む
    """

    name: str
    check: Check | Judge
    on_fail: OnFail

    def __post_init__(self) -> None:
        if self.on_fail not in get_args(OnFail):
            raise ValueError(f"on_fail は {get_args(OnFail)} のどれかです: {self.on_fail!r}")

    def evaluate(self, output: Any, stage_input: Any) -> tuple[bool, list[Finding]]:
        """機械的な点検を掛ける。採点役のゲートは Pipeline が評価する。"""
        if isinstance(self.check, Judge):
            raise TypeError(f"ゲート {self.name!r} は採点役です。Pipeline.gate で足して、Pipeline.run の中で評価します")
        result = self.check(output, stage_input)
        if isinstance(result, bool):
            return result, []
        if result is None or isinstance(result, (str, dict)):  # 1 字ずつ・キーだけの指摘に化けるのを止める
            raise TypeError(
                f"ゲート {self.name!r} の check は bool か指摘の list を返してください: {type(result).__name__}"
            )
        findings = list(result)
        return not findings, findings


class GateBlocked(Exception):
    """block のゲートが落ちて、実行を止めた。`result` に止まるまでの結果が入る。"""

    def __init__(self, stage: str, gate: str, findings: list[Finding]) -> None:
        super().__init__(f"stopped at gate {gate!r} (stage {stage!r}): {findings}")
        self.stage = stage
        self.gate = gate
        self.findings = findings
        self.result: Any = None  # Pipeline.run が RunResult を入れる
