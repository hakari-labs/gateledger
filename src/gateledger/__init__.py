"""gateledger: 多段の LLM パイプラインに、合否と料金の受領記録を残す。サーバー不要。"""

__version__ = "0.0.1"  # ledger が記録に書くので、下の import より先に置く

from .gate import Gate, GateBlocked
from .ledger import Ledger
from .pipeline import Pipeline, RunResult, StageContext
from .prices import PriceTable, UnknownModelError, Usage
from .providers import AnthropicProvider, Completion, FakeProvider, FakeReply, Provider
from .report import summarize

__all__ = [
    "AnthropicProvider",
    "Completion",
    "FakeProvider",
    "FakeReply",
    "Gate",
    "GateBlocked",
    "Ledger",
    "Pipeline",
    "PriceTable",
    "Provider",
    "RunResult",
    "StageContext",
    "UnknownModelError",
    "Usage",
    "summarize",
]
