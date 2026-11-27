from types import SimpleNamespace

import pytest

from gateledger import AnthropicProvider, FakeProvider

from conftest import reply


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
        usage=SimpleNamespace(input_tokens=10, output_tokens=5, cache_read_input_tokens=None,
                              cache_creation_input_tokens=3),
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
