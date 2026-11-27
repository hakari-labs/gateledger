"""LLM の受け口。ライブラリが知る必要があるのは、応えたモデルとトークン数だけ。

実装は 2 つ:
- FakeProvider: 決まった応答を順に返す (テストとデモ用)
- AnthropicProvider: Anthropic の Python SDK で呼ぶ (`pip install gateledger[anthropic]`)
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict, Field

from .prices import Usage


class Completion(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    text: str
    model_served: str  # 応答の側に書いてあったモデル。頼んだモデルと違うことがある
    usage: Usage
    stop_reason: str | None = None
    raw: Any = Field(default=None, exclude=True, repr=False)


class Provider(Protocol):
    def complete(self, model: str, messages: list[dict[str, Any]], **kwargs: Any) -> Completion: ...


@dataclass(frozen=True)
class FakeReply:
    text: str
    usage: Usage
    served: str | None = None  # None なら頼んだモデルが応えたことにする
    stop_reason: str = "end_turn"


class FakeProvider:
    """渡した応答を、呼ばれた順に 1 つずつ返す。受けた依頼は `requests` に残る。"""

    def __init__(self, replies: Iterable[FakeReply]) -> None:
        self._replies = list(replies)
        self.requests: list[dict[str, Any]] = []

    def complete(self, model: str, messages: list[dict[str, Any]], **kwargs: Any) -> Completion:
        if len(self.requests) >= len(self._replies):
            raise RuntimeError(f"FakeProvider の応答を使い切りました ({len(self._replies)} 件)")
        reply = self._replies[len(self.requests)]
        self.requests.append({"model": model, "messages": messages, **kwargs})
        return Completion(
            text=reply.text, model_served=reply.served or model, usage=reply.usage, stop_reason=reply.stop_reason
        )


# 安全の判定で断られた時に、サーバー側で別のモデルへ振り替えられるモデル (2026-11 の SDK の説明による)
_SERVER_FALLBACK_MODELS = frozenset(
    {"claude-fable-5-2", "claude-fable-5-1", "claude-opus-5-5", "claude-opus-5", "claude-sonnet-5-5"}
)
_FALLBACK_BETA = "server-side-fallback-2026-07-01"


class AnthropicProvider:
    """Anthropic の Messages API で呼ぶ。

    `fallbacks` (既定 "default") は、安全の判定で断られた時にサーバー側で別のモデルへ振り替える設定。
    振り替えが起きると、応答の `model` が頼んだモデルと違う値になり、そのまま記録に残る。
    注意: 振り替えの前に途中まで出た分は元のモデルの単価で請求されるが、ここでは応答の合計の
    トークンを応えたモデルの単価で計算する (週 1 の範囲の近似)。振り替えを使わない時は None を渡す。
    """

    def __init__(self, client: Any = None, *, max_tokens: int = 16_000, fallbacks: str | list | None = "default"):
        if client is None:
            try:
                import anthropic
            except ImportError as e:
                raise ImportError("AnthropicProvider には `pip install gateledger[anthropic]` が要ります") from e
            client = anthropic.Anthropic()  # 鍵は環境 (ANTHROPIC_API_KEY など) から SDK が読む
        self.client = client
        self.max_tokens = max_tokens
        self.fallbacks = fallbacks

    def complete(self, model: str, messages: list[dict[str, Any]], **kwargs: Any) -> Completion:
        kwargs.setdefault("max_tokens", self.max_tokens)
        if self.fallbacks is not None and model in _SERVER_FALLBACK_MODELS:
            resp = self.client.beta.messages.create(
                model=model, messages=messages, betas=[_FALLBACK_BETA], fallbacks=self.fallbacks, **kwargs
            )
        else:
            resp = self.client.messages.create(model=model, messages=messages, **kwargs)
        u = resp.usage
        return Completion(
            text="".join(block.text for block in resp.content if block.type == "text"),
            model_served=resp.model,
            usage=Usage(
                input=u.input_tokens,
                output=u.output_tokens,
                cache_read=u.cache_read_input_tokens or 0,
                cache_write=u.cache_creation_input_tokens or 0,
            ),
            stop_reason=resp.stop_reason,
            raw=resp,
        )
