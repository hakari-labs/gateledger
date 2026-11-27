"""採点役 (Judge): 版つきの基準で、LLM にステージの出力を採点させるゲートの点検。

使い方は機械的な点検と同じで、`Gate(名前, check=Judge(...), on_fail=...)` と書く。
採点役のゲートは、同じステージの機械的なゲートの後に回る (安い点検で落ちた物に払わない)。

- 基準の版は、基準のファイルの中身 (と採点を頼む決まり文句) の SHA-256 から作る。中身を直せば版が変わり、
  前の判定も校正も使われなくなる。版の付け忘れが起きない。
- 判定の再利用は「採点役に見せた物の指紋 + 基準の版」で引く。モデルは鍵に入れず、記録に残す。
- 止める権限 (block) は、人との一致を測って基準を満たした採点役の判定にだけある (calibration.py)。
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, ValidationError

from .records import Finding, _jsonable

View = Callable[[Any, Any], Any]

# 採点を頼む決まり文句。基準 (system に置く) の後ろに、採点する物と答えの形を渡す。
# ここを変えると判定が変わり得るので、基準の版の計算に含める。
TASK = """Grade the item below against the rubric in the system prompt.
Reply with exactly one JSON object and nothing else:
{"verdict": "pass" or "fail", "score": a number from 0 to 1 (optional), "findings": [{"reason": "why it fails", ...}]}
List one finding per problem. Use an empty list when the verdict is pass.

Item (JSON):
"""


@dataclass(frozen=True)
class Rubric:
    """採点の基準。`id` (名前@版) が記録と再利用の鍵に入る。"""

    name: str
    text: str

    @classmethod
    def load(cls, path: str | Path) -> Rubric:
        p = Path(path)
        return cls(p.stem, p.read_text(encoding="utf-8"))

    @property
    def version(self) -> str:
        return hashlib.sha256((TASK + self.text).encode("utf-8")).hexdigest()[:12]

    @property
    def id(self) -> str:
        return f"{self.name}@{self.version}"


def _output_only(output: Any, stage_input: Any) -> Any:
    return output


class JudgeReply(BaseModel):
    verdict: Literal["pass", "fail"]
    score: float | None = Field(default=None, ge=0, le=1)
    findings: list[Finding] = []


class Judge:
    """採点役。`model` は頼むモデル (料金表に無ければゲートを足す時点でエラー)。

    `view(output, stage_input)` で、採点役に見せる物を選ぶ (既定は出力だけ)。引用の支えを見るなら根拠も入れる。
    None を返すと、見せる物が無いとして採点しない (払わず合格。数の決まらない主張を 1 つずつ採点する時の空きの枠)。
    再利用の鍵の指紋は、この見せた物から取る。見せる物が変われば採点し直す。
    """

    def __init__(self, rubric: str | Path | Rubric, *, model: str, view: View = _output_only) -> None:
        self.rubric = rubric if isinstance(rubric, Rubric) else Rubric.load(rubric)
        self.model = model
        self.view = view

    def __repr__(self) -> str:
        return f"Judge({self.rubric.id!r}, model={self.model!r})"

    def messages(self, shown: Any) -> list[dict[str, Any]]:
        item = json.dumps(shown, ensure_ascii=False, indent=1, sort_keys=True, default=_jsonable)
        return [{"role": "user", "content": TASK + item}]

    def parse(self, text: str, served: str) -> JudgeReply:
        """応答から判定の JSON を読む。読めなければ止める (中身の失敗では別のモデルへ替えない)。"""
        start, end = text.find("{"), text.rfind("}")
        try:
            if start < 0 or end < start:
                raise ValueError("JSON がありません")
            return JudgeReply.model_validate(json.loads(text[start : end + 1]))
        except (ValueError, ValidationError) as e:
            raise ValueError(
                f"採点役 {served} の応答を判定として読めません ({self.rubric.id}): {e}。"
                f"応答の頭: {text[:200]!r}。基準のファイルが答えの形を上書きしていないか見てください"
            ) from None
