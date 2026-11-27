import pytest

from gateledger import FakeProvider, FakeReply, Ledger, Pipeline, PriceTable, Usage


@pytest.fixture
def prices() -> PriceTable:
    return PriceTable.bundled("2026-11")


@pytest.fixture
def make_pipe(tmp_path, prices):
    """返す応答を渡すと、tmp_path に記録する Pipeline を作る。"""

    def make(*replies: FakeReply) -> Pipeline:
        return Pipeline("t", ledger=Ledger(tmp_path), prices=prices, llm=FakeProvider(replies))

    return make


def reply(text: str = "ok", inp: int = 1_000, out: int = 100, served: str | None = None) -> FakeReply:
    return FakeReply(text, Usage(input=inp, output=out), served=served)
