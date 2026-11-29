"""gateledger: 多段の LLM パイプラインに、合否と料金の受領記録を残す。サーバー不要。"""

__version__ = "0.2.0"  # ledger が記録に書くので、下の import より先に置く

from .calibration import MIN_KAPPA, MIN_LABELS, Calibration
from .gate import Gate, GateBlocked
from .judge import Judge, Rubric
from .ledger import Ledger
from .pipeline import Pipeline, RunResult, StageContext
from .prices import PriceTable, UnknownModelError, Usage
from .providers import (
    AnthropicProvider,
    CallBudget,
    ClaudeCLIProvider,
    Completion,
    FakeProvider,
    FakeReply,
    Provider,
    RateLimited,
)
from .report import summarize
from .watch import WatchReport, watch

__all__ = [
    "MIN_KAPPA",
    "MIN_LABELS",
    "AnthropicProvider",
    "Calibration",
    "CallBudget",
    "ClaudeCLIProvider",
    "Completion",
    "FakeProvider",
    "FakeReply",
    "Gate",
    "GateBlocked",
    "Judge",
    "Ledger",
    "Pipeline",
    "PriceTable",
    "Provider",
    "RateLimited",
    "Rubric",
    "RunResult",
    "StageContext",
    "UnknownModelError",
    "Usage",
    "WatchReport",
    "summarize",
    "watch",
]
