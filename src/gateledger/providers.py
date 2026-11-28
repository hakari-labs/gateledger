"""LLM の受け口。ライブラリが知る必要があるのは、応えたモデルとトークン数だけ。

実装は 3 つと、包み 1 つ:
- FakeProvider: 決まった応答を順に返す (テストとデモ用)
- AnthropicProvider: Anthropic の Python SDK で呼ぶ (`pip install gateledger[anthropic]`)
- ClaudeCLIProvider: Claude Code の `claude -p` を 1 回の呼び出しとして使う (追加の依存なし)
- CallBudget: どの受け口でも包み、呼び出しの数が上限を超える前に止める
"""

from __future__ import annotations

import json
import subprocess
import tempfile
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from pydantic import BaseModel, Field

from .prices import Usage


class Completion(BaseModel):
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

    def __init__(
        self, client: Any = None, *, max_tokens: int = 16_000, fallbacks: str | list[dict[str, Any]] | None = "default"
    ) -> None:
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


class ClaudeCLIProvider:
    """`claude -p` を 1 回の呼び出しとして使う。料金表のモデル名 (claude-sonnet-5-5 など) で頼む。

    - 道具・設定・MCP を全部切り、指示は --system-prompt で置き換える (Claude Code の指示文を混ぜない)。
      作業場所の CLAUDE.md なども読ませないよう、空の一時ディレクトリで動かす。
    - 画像は stream-json の入力で、Messages API と同じ image ブロックのまま渡せる。
    - usage の読み方: CLI は依頼文をキャッシュに書くが、直接の 1 回の API 呼び出しではキャッシュは使われない。
      だからキャッシュの読み書きのトークンも input に足して記録する。記録の金額は「API の定価で同じ依頼を
      1 回送ったら幾らか」の換算になる (サブスクの中で呼んだ時の実際の支払いではない)。
    - CLI の生の応答は raw_dir に 1 件 1 ファイルで残す (監査用・既定は残さない)。
    - 利用の上限 (HTTP 429) は RateLimited で、ほかの誤りと分けて止める。
    """

    def __init__(self, *, raw_dir: Path | None = None, timeout: int = 600) -> None:
        self.raw_dir = raw_dir
        self.timeout = timeout

    def complete(self, model: str, messages: list[dict[str, Any]], *, system: str = "", **_: Any) -> Completion:
        lines = "".join(json.dumps({"type": "user", "message": m}) + "\n" for m in messages)
        cmd = [
            "claude",
            "-p",
            "--model",
            model,
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--verbose",
            "--tools",
            "",
            "--setting-sources",
            "",
            "--strict-mcp-config",
            "--no-session-persistence",
            "--system-prompt",
            system or "You are a careful assistant.",
        ]
        with tempfile.TemporaryDirectory() as cwd:
            proc = subprocess.run(
                cmd, input=lines, capture_output=True, text=True, cwd=cwd, timeout=self.timeout, check=False
            )  # 終了コードより result の行を見る (下で理由つきで止める)
        events = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
        result = next((e for e in events if e.get("type") == "result"), None)
        if result is None:
            raise RuntimeError(f"claude -p が結果を返しませんでした (終了 {proc.returncode}): {proc.stderr[-500:]}")
        if self.raw_dir is not None:
            self.raw_dir.mkdir(parents=True, exist_ok=True)
            (self.raw_dir / f"{result['session_id']}.json").write_text(json.dumps(result, ensure_ascii=False, indent=1))
        return completion_from_cli(result)


class RateLimited(RuntimeError):
    """claude -p が利用の上限 (HTTP 429) を返した。枠が戻ってから、同じ命令で続きから回す。"""


def completion_from_cli(result: dict[str, Any]) -> Completion:
    """`claude -p` の result の行を Completion にする。応えたモデルが 2 つ以上なら、1 件の記録にできないので止める。"""
    if result.get("api_error_status") == 429:
        raise RateLimited(f"claude -p が利用の上限に当たりました: {result.get('result')!r}")
    if result.get("is_error"):
        raise RuntimeError(f"claude -p がエラーを返しました: {result.get('result')!r}")
    served = list(result["modelUsage"])
    if len(served) != 1:
        raise RuntimeError(f"1 回の呼び出しで応えたモデルが 1 つではありません: {served}")
    u = result["usage"]
    prompt = u["input_tokens"] + u.get("cache_creation_input_tokens", 0) + u.get("cache_read_input_tokens", 0)
    return Completion(
        text=result["result"],
        model_served=served[0],
        usage=Usage(input=prompt, output=u["output_tokens"]),
        stop_reason=result.get("stop_reason"),
        raw=result,
    )


class CallBudget:
    """受け口を包み、呼び出しの数を数えて、上限を超える前に止める。数えた数は `used` に残る。"""

    def __init__(self, inner: Provider, limit: int) -> None:
        self.inner, self.limit, self.used = inner, limit, 0

    def complete(self, model: str, messages: list[dict[str, Any]], **kwargs: Any) -> Completion:
        if self.used >= self.limit:
            raise RuntimeError(f"LLM の呼び出しが上限 {self.limit} 回に達しました (使った回数 {self.used})")
        self.used += 1
        return self.inner.complete(model, messages, **kwargs)
