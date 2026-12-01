import pytest
from conftest import reply

from gateledger import Ledger, Pipeline, PriceTable, UnknownModelError, Usage
from gateledger.records import CallRecord, RunEnd


def test_単価どおりに金額を出す(prices):
    # Opus 5.5: 入力 $4 / 出力 $20 / キャッシュ読み $0.20 (100 万トークンあたり)
    usage = Usage(input=1_000_000, output=100_000, cache_read=1_000_000)
    assert prices.cost("claude-opus-5-5", usage) == pytest.approx(4.0 + 2.0 + 0.2)


def test_長いプロンプトは上の単価になる(prices):
    short = Usage(input=100_000, output=1_000)
    long = Usage(input=100_001, output=1_000)
    assert prices.cost("claude-haiku-5-5", short) == pytest.approx(0.1 * 0.1 + 0.001 * 0.5)
    assert prices.cost("claude-haiku-5-5", long) == pytest.approx(0.100001 * 0.5 + 0.001 * 2.5)


def test_料金表に無いモデルはエラー(prices):
    with pytest.raises(UnknownModelError):
        prices.cost("claude-imaginary-9", Usage(input=1))


def test_料金表に無いモデルはステージを足す時点でエラー(tmp_path, prices):
    pipe = Pipeline("t", ledger=Ledger(tmp_path), prices=prices)
    with pytest.raises(UnknownModelError):
        pipe.stage("s", model="claude-imaginary-9")


def test_応えたモデルが料金表に無い時は金額を空にして記録しエラー(make_pipe):
    pipe = make_pipe(reply(served="claude-imaginary-9"))

    @pipe.stage("s", model="claude-opus-5-5")
    def s(ctx, x):
        return ctx.llm.complete([{"role": "user", "content": x}]).text

    with pytest.raises(UnknownModelError):
        pipe.run("q")
    records = pipe.ledger.read(pipe.ledger.latest())
    call = next(r for r in records if isinstance(r, CallRecord))
    assert call.cost_usd is None  # 0 円とは書かない
    assert call.usage.input == 1_000
    assert isinstance(records[-1], RunEnd) and records[-1].status == "error"


def test_料金表の書き間違いは読み込みで落ちる(tmp_path):
    path = tmp_path / "p.toml"
    path.write_text('as_of = "x"\n[models.m]\ninput = 1\noutput = 1\ncache_read = 1\ncache_wirte = 1\n')
    with pytest.raises(ValueError):
        PriceTable.load(path)


def test_同梱に無い料金表の名前は_ある名前を挙げて落ちる():
    with pytest.raises(FileNotFoundError, match="2026-11"):
        PriceTable.bundled("1999-01")
