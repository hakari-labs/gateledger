"""劣化の見張り。基準の実行の群と、新しい実行の群を比べて「劣化の疑い」を出す。

合図は 2 種類ある。
- 事実の変化 (検定しない): 新しい群にだけ現れた「応えたモデル」(ステージごと・採点役の基準ごと)、
  片方の群にしか無いステージ・ゲート・採点役の基準 (基準の版が変われば、別の基準として現れる)。
- 量の変化 (検定する): ステージごとの 1 実行あたりの金額、採点役の基準ごとの 1 実行あたりの金額・不合格率・
  1 実行あたりの判定の数、機械的なゲートの不合格率、run_end が ok でない実行の割合。
  ゲートは最後の試行の判定を数え、免除は数えない。採点役のゲートで採点しなかった枠 (view が None) も数えない。

検定の単位は実行。1 実行の中の判定は互いに似るので、判定を 1 件ずつ独立に扱うと誤報が増える。
値は群ごとに「分子の和 ÷ 分母の和」で出し、実行の所属を入れ替える並べ替え検定 (両側・種を固定) で p を出す。
量の合図は 1 回の比べで十数個になるので、Holm の補正で「どれか 1 つでも誤って鳴る確率」を alpha に抑える。
入れ替えても値が変わらない合図 (全部の実行で同じ値) は、鳴りようがないので検定の数に入れない。
表示には、実行の単位で引き直すブートストラップの、差の 95% 区間を付ける。
"""

from __future__ import annotations

import random
import re
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

from .ledger import Ledger
from .records import CallRecord, GateRecord, Record, RunEnd, RunStart, StageRecord, record_adapter

Metric = Literal[
    "cost_per_run", "judge_cost_per_run", "judge_fail_rate", "judged_per_run", "gate_fail_rate", "not_ok_rate"
]
METRIC_LABELS: dict[str, str] = {
    "cost_per_run": "cost / run",
    "judge_cost_per_run": "judge cost / run",
    "judge_fail_rate": "judge fail rate",
    "judged_per_run": "judged items / run",
    "gate_fail_rate": "gate fail rate",
    "not_ok_rate": "runs not ok",
}
MONEY: frozenset[str] = frozenset({"cost_per_run", "judge_cost_per_run"})
RATES: frozenset[str] = frozenset({"judge_fail_rate", "gate_fail_rate", "not_ok_rate"})

Unit = tuple[float, float]  # 1 実行の (分子, 分母)


@dataclass(frozen=True)
class Side:
    """片方の群の値。value = 分子の和 ÷ 分母の和 (分母が 0 なら None)。"""

    value: float | None
    num: float
    den: float
    runs: int


@dataclass(frozen=True)
class Shift:
    """量の合図 1 つ。p と p_holm は検定しなかった時 (片方の分母が 0) に None。"""

    metric: Metric
    subject: str  # ステージ名・"ステージ/ゲート"・採点役の基準の版。実行全体の合図は ""
    baseline: Side
    current: Side
    diff: float | None  # current − baseline
    ci: tuple[float, float] | None  # 差の 95% 区間
    p: float | None
    p_holm: float | None = None
    flagged: bool = False


@dataclass(frozen=True)
class Change:
    """事実の変化 1 つ。"""

    kind: Literal["new_model", "appeared", "disappeared"]
    subject: str
    detail: str


@dataclass
class WatchReport:
    baseline_runs: list[str]
    current_runs: list[str]
    alpha: float
    changes: list[Change] = field(default_factory=list)
    shifts: list[Shift] = field(default_factory=list)  # 検定した合図 (p の小さい順)
    untested: list[Shift] = field(default_factory=list)  # 片方の分母が 0 で検定できなかった合図

    @property
    def flagged(self) -> list[Shift]:
        return [s for s in self.shifts if s.flagged]

    @property
    def suspect(self) -> bool:
        """劣化の疑いがあるか。事実の変化が 1 つでもあるか、補正の後でも言える量の変化がある。"""
        return bool(self.changes or self.flagged)


# ---------------------------------------------------------------- 1 実行から取る値


@dataclass
class _Facts:
    status: str
    costs: dict[str, float]  # 金額の主語 → 金額。主語は "stage:<名前>" か "judge:<基準の版>"
    served: dict[str, set[str]]  # 同じ主語 → 応えたモデル
    finals: dict[tuple[str, str], GateRecord]  # (ステージ, ゲート) → 最後の試行の判定
    stages: set[str]


def _facts(records: Sequence[Record]) -> _Facts:
    costs: dict[str, float] = defaultdict(float)
    served: dict[str, set[str]] = defaultdict(set)
    finals: dict[tuple[str, str], GateRecord] = {}
    stages: set[str] = set()
    status = "running"
    gate_rubric = {(r.stage, r.gate): r.judge.rubric for r in records if isinstance(r, GateRecord) and r.judge}
    for r in records:
        if isinstance(r, CallRecord):
            if r.gate is None:
                subject = f"stage:{r.stage}"
            else:
                subject = f"judge:{gate_rubric.get((r.stage, r.gate), f'{r.stage}/{r.gate}')}"
            costs[subject] += r.cost_usd or 0.0
            served[subject].add(r.model_served)
        elif isinstance(r, GateRecord):
            finals[(r.stage, r.gate)] = r  # 書かれた順なので、後の試行が上書きする
        elif isinstance(r, StageRecord):
            stages.add(r.stage)
        elif isinstance(r, RunEnd):
            status = r.status
    return _Facts(status, dict(costs), dict(served), finals, stages)


def _units(facts: Sequence[_Facts], judge_gates: set[tuple[str, str]]) -> dict[tuple[Metric, str], list[Unit]]:
    """合図ごとに、実行 1 つずつの (分子, 分母) を並べる (並びは facts と同じ)。"""
    subjects = sorted({s for f in facts for s in f.costs})
    gates = sorted({k for f in facts for k in f.finals} - judge_gates)
    rubrics = sorted({g.judge.rubric for f in facts for g in f.finals.values() if g.judge})
    out: dict[tuple[Metric, str], list[Unit]] = {}
    for s in subjects:
        kind: Metric = "judge_cost_per_run" if s.startswith("judge:") else "cost_per_run"
        out[(kind, s.split(":", 1)[1])] = [(f.costs.get(s, 0.0), 1.0) for f in facts]
    for rubric in rubrics:
        judged = [[g for g in f.finals.values() if g.judge and g.judge.rubric == rubric] for f in facts]
        out[("judge_fail_rate", rubric)] = [(sum(g.verdict == "fail" for g in js), len(js)) for js in judged]
        out[("judged_per_run", rubric)] = [(len(js), 1.0) for js in judged]
    for stage, gate in gates:
        rows = [f.finals.get((stage, gate)) for f in facts]
        out[("gate_fail_rate", f"{stage}/{gate}")] = [
            (float(g.verdict == "fail"), 1.0) if g is not None and g.verdict != "waived" else (0.0, 0.0) for g in rows
        ]
    out[("not_ok_rate", "")] = [(float(f.status != "ok"), 1.0) for f in facts]
    return out


# ---------------------------------------------------------------- 検定


def _ratio(units: Sequence[Unit]) -> float | None:
    den = sum(d for _, d in units)
    return sum(n for n, _ in units) / den if den else None


def _diff(base: Sequence[Unit], cur: Sequence[Unit]) -> float | None:
    a, b = _ratio(base), _ratio(cur)
    return None if a is None or b is None else b - a


def permutation_p(base: Sequence[Unit], cur: Sequence[Unit], rounds: int = 10_000, seed: int = 0) -> float:
    """実行の所属を入れ替える並べ替え検定の両側 p (差 = 新しい群の値 − 基準の群の値)。"""
    observed = _diff(base, cur)
    if observed is None:
        raise ValueError("片方の群の分母が 0 なので、差を出せません")
    pool = list(base) + list(cur)
    rng = random.Random(seed)
    extreme = 0
    for _ in range(rounds):
        rng.shuffle(pool)
        d = _diff(pool[: len(base)], pool[len(base) :])
        extreme += d is not None and abs(d) >= abs(observed) - 1e-12
    return (extreme + 1) / (rounds + 1)


def bootstrap_ci(
    base: Sequence[Unit], cur: Sequence[Unit], rounds: int = 10_000, seed: int = 0
) -> tuple[float, float] | None:
    """差の 95% 区間。群ごとに実行を引き直す。"""
    rng = random.Random(seed)
    diffs = []
    for _ in range(rounds):
        d = _diff([rng.choice(base) for _ in base], [rng.choice(cur) for _ in cur])
        if d is not None:
            diffs.append(d)
    if not diffs:
        return None
    diffs.sort()
    return diffs[int(len(diffs) * 0.025)], diffs[int(len(diffs) * 0.975) - 1]


def holm(pvalues: Sequence[float]) -> list[float]:
    """Holm の補正の p (入力と同じ順)。p_holm ≤ alpha なら、全部の合図のどれかが誤って鳴る確率を alpha に抑えて言える。"""
    order = sorted(range(len(pvalues)), key=lambda i: pvalues[i])
    out = [1.0] * len(pvalues)
    running = 0.0
    for rank, i in enumerate(order):
        running = max(running, min(1.0, (len(pvalues) - rank) * pvalues[i]))
        out[i] = running
    return out


def _constant(units: Sequence[Unit]) -> bool:
    """どの実行も同じ比なら、入れ替えても値が変わらないので鳴りようがない。"""
    return len({round(n / d, 12) for n, d in units if d}) <= 1


# ---------------------------------------------------------------- 比べる


def watch(
    baseline: Sequence[Sequence[Record]],
    current: Sequence[Sequence[Record]],
    *,
    alpha: float = 0.05,
    rounds: int = 10_000,
    seed: int = 0,
) -> WatchReport:
    """基準の群と新しい群 (どちらも実行の記録の列) を比べる。"""
    if not baseline or not current:
        raise ValueError(f"比べるには両方の群に実行が要ります (基準 {len(baseline)} 本・新しい {len(current)} 本)")
    report = WatchReport([_run_id(r) for r in baseline], [_run_id(r) for r in current], alpha)
    base, cur = [_facts(r) for r in baseline], [_facts(r) for r in current]
    report.changes = _changes(base, cur)

    judge_gates = {k for f in base + cur for k, g in f.finals.items() if g.judge is not None}
    shifts: list[Shift] = []
    for (metric, subject), units in _units(base + cur, judge_gates).items():
        a, b = units[: len(base)], units[len(base) :]
        sides = (_side(a), _side(b))
        if sides[0].den == 0 or sides[1].den == 0:
            report.untested.append(Shift(metric, subject, *sides, None, None, None))
        elif not _constant(units):
            p = permutation_p(a, b, rounds, seed)
            shifts.append(Shift(metric, subject, *sides, _diff(a, b), bootstrap_ci(a, b, rounds, seed), p))
    adjusted = holm([s.p for s in shifts if s.p is not None])
    report.shifts = sorted(
        (replace(s, p_holm=q, flagged=q <= alpha) for s, q in zip(shifts, adjusted, strict=True)),
        key=lambda s: (s.p_holm or 1.0, s.p or 1.0),
    )
    return report


def _side(units: Sequence[Unit]) -> Side:
    return Side(_ratio(units), sum(n for n, _ in units), sum(d for _, d in units), len(units))


def _run_id(records: Sequence[Record]) -> str:
    return records[0].run_id if records else ""


def _changes(base: Sequence[_Facts], cur: Sequence[_Facts]) -> list[Change]:
    out: list[Change] = []
    seen: dict[str, set[str]] = defaultdict(set)
    for f in base:
        for subject, models in f.served.items():
            seen[subject] |= models
    new: dict[tuple[str, str], int] = defaultdict(int)
    for f in cur:
        for subject, models in f.served.items():
            for m in models - seen[subject]:
                new[(subject, m)] += 1
    for (subject, model), runs in sorted(new.items()):
        known = ", ".join(sorted(seen[subject])) or "nothing"
        out.append(
            Change("new_model", _subject(subject), f"{model} answered in {runs} of {len(cur)} runs (before: {known})")
        )

    def parts(facts: Sequence[_Facts]) -> set[str]:
        keys = set()
        for f in facts:
            keys |= {f"stage {s}" for s in f.stages}
            keys |= {f"gate {s}/{g}" for s, g in f.finals}
            keys |= {f"judge {g.judge.rubric}" for g in f.finals.values() if g.judge}
        return keys

    before, after = parts(base), parts(cur)
    out += [Change("appeared", k, "only in the current runs") for k in sorted(after - before)]
    out += [Change("disappeared", k, "only in the baseline runs") for k in sorted(before - after)]
    return out


def _subject(key: str) -> str:
    kind, name = key.split(":", 1)
    return f"judge {name}" if kind == "judge" else f"stage {name}"


# ---------------------------------------------------------------- 期間で選ぶ


def parse_duration(text: str) -> timedelta:
    """'30m'・'12h'・'14d' を timedelta に。"""
    m = re.fullmatch(r"(\d+)([mhd])", text.strip())
    if m is None:
        raise ValueError(f"期間は 30m・12h・14d の形で書いてください: {text!r}")
    n, unit = int(m.group(1)), m.group(2)
    return {"m": timedelta(minutes=n), "h": timedelta(hours=n), "d": timedelta(days=n)}[unit]


def select_runs(
    ledger: Ledger,
    *,
    window: timedelta,
    baseline: timedelta,
    pipeline: str | None = None,
    now: datetime | None = None,
) -> tuple[list[list[Record]], list[list[Record]]]:
    """終わった実行を、始まった時刻で 2 つに分ける: 新しい群 = (now − window, now]、基準 = その前の baseline の長さ。

    run_end の無い実行 (まだ動いている・途中で落ちた) は入れない。pipeline を省いて 2 種類以上が混ざれば止める。
    """
    now = now or datetime.now(UTC)
    split, start = now - window, now - window - baseline
    base: list[list[Record]] = []
    cur: list[list[Record]] = []
    names: set[str] = set()
    for run_id in ledger.runs():
        first = _first_record(ledger.path(run_id))
        if not isinstance(first, RunStart) or (pipeline is not None and first.pipeline != pipeline):
            continue
        ts = datetime.fromisoformat(first.ts)
        if not start < ts <= now:
            continue
        records = ledger.read(run_id)
        if not isinstance(records[-1], RunEnd):
            continue
        names.add(first.pipeline)
        (cur if ts > split else base).append(records)
    if len(names) > 1:
        raise ValueError(f"違うパイプラインの実行が混ざっています: {sorted(names)}。--pipeline で 1 つに絞ってください")
    return base, cur


def _first_record(path: Path) -> Record | None:
    with path.open(encoding="utf-8") as f:
        line = f.readline()
    return record_adapter.validate_json(line) if line.strip() else None


# ---------------------------------------------------------------- 表示


def render_watch(report: WatchReport) -> str:
    lines = [
        f"Watch  baseline {len(report.baseline_runs)} runs  current {len(report.current_runs)} runs",
        "Result: degradation suspected" if report.suspect else "Result: no degradation found",
        "",
        "Changes (facts, not tested)",
    ]
    lines += [f"  ! {c.kind:<11} {c.subject}: {c.detail}" for c in report.changes] or ["  none"]
    lines += [
        "",
        (
            f"Shifts (permutation test over runs, Holm-adjusted over {len(report.shifts)} signals, "
            f"family-wise α {report.alpha:g}; constant signals are not tested)"
        ),
    ]
    rows = [
        (
            "!" if s.flagged else " ",
            f"{METRIC_LABELS[s.metric]} {s.subject}".strip(),
            _value(s.metric, s.baseline),
            _value(s.metric, s.current),
            _ci(s),
            f"{s.p:.4f}" if s.p is not None else "",
            f"{s.p_holm:.4f}" if s.p_holm is not None else "",
        )
        for s in report.shifts
    ]
    if rows:
        header = ("", "signal", "baseline", "current", "diff [95% CI]", "p", "p_holm")
        widths = [max(len(r[i]) for r in [header, *rows]) for i in range(len(header))]
        for r in [header, *rows]:
            lines.append("  " + "  ".join(c.ljust(w) for c, w in zip(r, widths, strict=True)).rstrip())
    else:
        lines.append("  none")
    if report.untested:
        names = ", ".join(f"{METRIC_LABELS[s.metric]} {s.subject}".strip() for s in report.untested)
        lines += ["", f"Not tested (no observations on one side): {names}"]
    return "\n".join(lines) + "\n"


def _value(metric: str, side: Side) -> str:
    if side.value is None:
        return f"n/a (runs {side.runs})"
    if metric in MONEY:
        return f"${side.value:.4f} (runs {side.runs})"
    if metric in RATES:
        return f"{side.value:.0%} ({side.num:g}/{side.den:g})"
    return f"{side.value:.2f} (runs {side.runs})"


def _ci(s: Shift) -> str:
    if s.diff is None:
        return ""
    text = _signed(s.metric, s.diff)
    return text + (f" [{_signed(s.metric, s.ci[0])}, {_signed(s.metric, s.ci[1])}]" if s.ci else "")


def _signed(metric: str, x: float) -> str:
    if metric in MONEY:
        return f"{x:+.4f}"
    if metric in RATES:
        return f"{x * 100:+.0f}pt"
    return f"{x:+.2f}"
