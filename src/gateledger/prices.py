"""日付つきの料金表から、1 回の呼び出しの金額を出す。

決まり: 料金表に無いモデルはエラーにする。0 円として記録すると費用が見えなくなるため。
"""

from __future__ import annotations

import tomllib
from importlib import resources
from pathlib import Path

from pydantic import BaseModel, ConfigDict, NonNegativeInt

_PER_TOKEN = 1 / 1_000_000  # 料金表の単価は 100 万トークンあたり


class UnknownModelError(LookupError):
    """料金表に無いモデルで料金を出そうとした。"""

    def __init__(self, model: str, as_of: str) -> None:
        super().__init__(f"料金表 ({as_of}) に {model!r} がありません。料金表に足してから呼んでください")
        self.model = model


class Usage(BaseModel):
    """1 回の呼び出しのトークン数。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    input: NonNegativeInt = 0
    output: NonNegativeInt = 0
    cache_read: NonNegativeInt = 0
    cache_write: NonNegativeInt = 0

    @property
    def prompt(self) -> int:
        """プロンプト側の合計 (キャッシュの読み書きを含む)。"""
        return self.input + self.cache_read + self.cache_write

    def __add__(self, other: Usage) -> Usage:
        return Usage(
            input=self.input + other.input,
            output=self.output + other.output,
            cache_read=self.cache_read + other.cache_read,
            cache_write=self.cache_write + other.cache_write,
        )


class _Rates(BaseModel):
    model_config = ConfigDict(extra="forbid")

    input: float
    output: float
    cache_read: float
    cache_write: float

    def cost(self, usage: Usage) -> float:
        return _PER_TOKEN * (
            usage.input * self.input
            + usage.output * self.output
            + usage.cache_read * self.cache_read
            + usage.cache_write * self.cache_write
        )


class _LongRates(_Rates):
    above_prompt_tokens: int


class ModelPrice(_Rates):
    """1 モデルの単価。長いプロンプトで単価が上がるモデルは `long` を持つ。"""

    long: _LongRates | None = None

    def cost(self, usage: Usage) -> float:
        if self.long is not None and usage.prompt > self.long.above_prompt_tokens:
            return self.long.cost(usage)
        return super().cost(usage)


class PriceTable(BaseModel):
    """日付つきの料金表。`as_of` は記録に残り、どの料金で計算したかが後から分かる。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    as_of: str
    source: str = ""
    models: dict[str, ModelPrice]

    @classmethod
    def load(cls, path: str | Path) -> PriceTable:
        with open(path, "rb") as f:
            return cls.model_validate(tomllib.load(f))

    @classmethod
    def bundled(cls, name: str = "2026-11") -> PriceTable:
        """パッケージに同梱した料金表を読む。"""
        tables = resources.files("gateledger.price_tables")
        try:
            data = tables.joinpath(f"{name}.toml").read_bytes()
        except FileNotFoundError:
            have = sorted(p.name.removesuffix(".toml") for p in tables.iterdir() if p.name.endswith(".toml"))
            raise FileNotFoundError(
                f"同梱の料金表に {name!r} がありません (あるのは {', '.join(have)})。"
                "自分の料金表を使う時は PriceTable.load(パス) で読んでください"
            ) from None
        return cls.model_validate(tomllib.loads(data.decode("utf-8")))

    def require(self, model: str) -> ModelPrice:
        try:
            return self.models[model]
        except KeyError:
            raise UnknownModelError(model, self.as_of) from None

    def cost(self, model: str, usage: Usage) -> float:
        return self.require(model).cost(usage)
