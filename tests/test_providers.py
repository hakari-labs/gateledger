import json
import subprocess
from types import SimpleNamespace

import pytest
from conftest import reply

from gateledger import AnthropicProvider, CallBudget, ClaudeCLIProvider, FakeProvider, Ledger, Pipeline, RateLimited
from gateledger.providers import completion_from_cli


def test_偽物は順に返し使い切るとエラー():
    llm = FakeProvider([reply("a")])
    assert llm.complete("claude-opus-5-5", []).text == "a"
    with pytest.raises(RuntimeError):
        llm.complete("claude-opus-5-5", [])


def _response(model):
    return SimpleNamespace(
        model=model,
        stop_reason="end_turn",
        content=[SimpleNamespace(type="thinking"), SimpleNamespace(type="text", text="答え")],
        usage=SimpleNamespace(
            input_tokens=10, output_tokens=5, cache_read_input_tokens=None, cache_creation_input_tokens=3
        ),
    )


class _Messages:
    def __init__(self, served):
        self.served, self.kwargs = served, None

    def create(self, **kwargs):
        self.kwargs = kwargs
        return _response(self.served)


def test_anthropicの応答を受け口の形に直す():
    client = SimpleNamespace(messages=_Messages("claude-haiku-5-5"), beta=SimpleNamespace(messages=_Messages("x")))
    c = AnthropicProvider(client).complete("claude-haiku-5-5", [{"role": "user", "content": "q"}])
    assert (c.text, c.model_served, c.stop_reason) == ("答え", "claude-haiku-5-5", "end_turn")
    assert (c.usage.input, c.usage.output, c.usage.cache_read, c.usage.cache_write) == (10, 5, 0, 3)
    assert client.messages.kwargs["max_tokens"] == 16_000


def test_振り替えに対応するモデルはfallbacksを付けて呼ぶ():
    beta = _Messages("claude-sonnet-5")  # 振り替えで別のモデルが応えた
    client = SimpleNamespace(messages=_Messages("unused"), beta=SimpleNamespace(messages=beta))
    c = AnthropicProvider(client).complete("claude-sonnet-5-5", [])
    assert beta.kwargs["fallbacks"] == "default"
    assert c.model_served == "claude-sonnet-5"


def _cli_result(**over):
    result = {
        "type": "result",
        "session_id": "s1",
        "result": "ok",
        "stop_reason": "end_turn",
        "is_error": False,
        "usage": {
            "input_tokens": 2,
            "cache_creation_input_tokens": 2732,
            "cache_read_input_tokens": 10,
            "output_tokens": 977,
        },
        "modelUsage": {"claude-sonnet-5-5": {}},
    }
    return {**result, **over}


def test_claude_cliは道具と設定を切って呼び_キャッシュの読み書きも入力として数える(monkeypatch, tmp_path):
    seen = {}

    def run(cmd, **kw):
        seen.update(cmd=cmd, **kw)
        stdout = json.dumps({"type": "system"}) + "\n" + json.dumps(_cli_result()) + "\n"
        return SimpleNamespace(stdout=stdout, stderr="", returncode=0)

    monkeypatch.setattr(subprocess, "run", run)
    msg = {"role": "user", "content": "q"}
    c = ClaudeCLIProvider(raw_dir=tmp_path / "raw").complete("claude-sonnet-5-5", [msg], system="sys")

    assert (c.text, c.model_served, c.usage.input, c.usage.output) == ("ok", "claude-sonnet-5-5", 2744, 977)
    cmd = seen["cmd"]
    assert cmd[cmd.index("--model") + 1] == "claude-sonnet-5-5"
    assert cmd[cmd.index("--tools") + 1] == "" and cmd[cmd.index("--system-prompt") + 1] == "sys"
    assert json.loads(seen["input"]) == {"type": "user", "message": msg}
    assert json.loads((tmp_path / "raw" / "s1.json").read_text())["result"] == "ok"


def test_claude_cliが結果の行を返さなければ理由つきで止める(monkeypatch):
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: SimpleNamespace(stdout="", stderr="boom", returncode=1))
    with pytest.raises(RuntimeError, match="終了 1.*boom"):
        ClaudeCLIProvider().complete("claude-sonnet-5-5", [])


def test_claude_cliの利用の上限はほかの誤りと分けて止める():
    with pytest.raises(RateLimited, match="weekly limit"):
        completion_from_cli(_cli_result(is_error=True, api_error_status=429, result="You've hit your weekly limit"))
    with pytest.raises(RuntimeError, match="エラー") as e:
        completion_from_cli(_cli_result(is_error=True, result="bad"))
    assert not isinstance(e.value, RateLimited)
    with pytest.raises(RuntimeError, match="1 つではありません"):
        completion_from_cli(_cli_result(modelUsage={"claude-sonnet-5-5": {}, "claude-haiku-5-5": {}}))


def test_回数の上限は超える前に止め_止めた呼び出しは中へ届かない():
    inner = FakeProvider([reply("a"), reply("b"), reply("c")])
    budget = CallBudget(inner, limit=2)
    assert [budget.complete("claude-opus-5-5", []).text for _ in range(2)] == ["a", "b"]
    with pytest.raises(RuntimeError, match="上限 2 回"):
        budget.complete("claude-opus-5-5", [])
    assert (budget.used, len(inner.requests)) == (2, 2)


def test_回数の上限の包みはそのままPipelineの受け口になる(tmp_path, prices):
    budget = CallBudget(FakeProvider([reply("a")]), limit=1)
    pipe = Pipeline("t", ledger=Ledger(tmp_path), prices=prices, llm=budget)

    @pipe.stage("s", model="claude-opus-5-5")
    def s(ctx, q):
        return ctx.llm.complete([{"role": "user", "content": q}]).text

    assert pipe.run("q").output == "a"
    assert budget.used == 1
