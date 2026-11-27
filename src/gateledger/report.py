"""1 回の実行のレポート。ステージごとのトークン・金額・ゲートの合否と、理由別の金額を出す。

出し方は 3 つ: 端末の表 (render_text)・README に貼る画像 (render_svg)・表つきの頁 (render_html)。
"""

from __future__ import annotations

import unicodedata
from collections import defaultdict
from dataclasses import dataclass, field
from html import escape

from .prices import Usage
from .records import REASONS, CallRecord, Finding, GateRecord, Judgment, Record, RunEnd, RunStart, StageRecord

REASON_LABELS = {"initial": "initial", "repair": "repair", "rejudge": "re-judge", "fallback": "fallback"}
VERDICT_LABELS = {"pass": "pass", "fail": "fail", "waived": "waived"}


# ---------------------------------------------------------------- 集計


@dataclass
class GateSummary:
    stage: str
    gate: str
    on_fail: str
    verdicts: list[str]  # 試行の順
    findings: list[Finding]  # 最後の試行の指摘
    first_findings: list[Finding]  # 1 回目の指摘 (直して合格した時に見せる)
    waive_reason: str | None
    judges: list[Judgment] = field(default_factory=list)  # 採点役のゲートの判定 (試行の順)

    @property
    def judge(self) -> Judgment | None:
        """最後の試行の判定。機械的なゲートと免除は None。"""
        return self.judges[-1] if self.judges else None

    @property
    def final(self) -> str:
        return self.verdicts[-1]

    @property
    def effective_on_fail(self) -> str:
        """実際に効いた扱い。止める権限の無い採点役の block は advisory (記録だけして進んだ)。"""
        if self.on_fail == "block" and self.judge is not None and not self.judge.can_block:
            return "advisory"
        return self.on_fail

    @property
    def repaired(self) -> bool:
        """1 回目に落ち、直して合格した。"""
        return self.final == "pass" and "fail" in self.verdicts

    @property
    def tone(self) -> str:
        """good (そのまま合格) / warning (直して合格・記録のみの不合格) / critical (停止・直しても不合格) / neutral (免除)。

        色は warning と critical にだけ使い、必ず記号と言葉を添える。
        """
        if self.final == "waived":
            return "neutral"
        if self.final == "pass":
            return "warning" if self.repaired else "good"
        return "warning" if self.effective_on_fail in ("record", "advisory") else "critical"

    @property
    def mark(self) -> str:
        return {"pass": "✓", "waived": "–"}.get(self.final) or ("!" if self.tone == "warning" else "✗")

    @property
    def label(self) -> str:
        if self.final == "waived":
            return "waived"
        if self.final == "pass":
            return "pass (repaired)" if self.repaired else "pass"
        if self.effective_on_fail == "block":
            return "fail (stopped)"
        if self.effective_on_fail == "advisory" and self.judge is not None:
            return f"fail ({_advisory_short(self.judge)})"
        if self.on_fail == "repair":
            return "fail after repair" if len(self.verdicts) > 1 else "fail"
        return "fail (recorded)"


@dataclass
class StageSummary:
    name: str
    model: str | None
    status: str = "ok"
    attempts: int = 0
    calls: list[CallRecord] = field(default_factory=list)
    gates: list[GateSummary] = field(default_factory=list)

    @property
    def usage(self) -> Usage:
        return sum((c.usage for c in self.calls), Usage())

    @property
    def cost(self) -> float | None:
        """金額。料金表に無いモデルの呼び出しを含む時は None (0 円とは書かない)。"""
        if any(c.cost_usd is None for c in self.calls):
            return None
        return sum(c.cost_usd or 0.0 for c in self.calls)

    @property
    def cost_by_reason(self) -> dict[str, float]:
        return _by_reason(self.calls)

    @property
    def own_calls(self) -> list[CallRecord]:
        """ステージ自身の呼び出し (採点役の呼び出しを除く)。"""
        return [c for c in self.calls if c.gate is None]

    @property
    def served(self) -> list[str]:
        return list(dict.fromkeys(c.model_served for c in self.own_calls))

    @property
    def mismatched(self) -> bool:
        return any(c.mismatch for c in self.own_calls)


@dataclass
class RunSummary:
    run_id: str
    pipeline: str
    prices: str
    version: str
    started: str
    status: str = "running"  # run_end が無い (途中で落ちた) 時はこのまま
    error: str | None = None
    stages: list[StageSummary] = field(default_factory=list)

    @property
    def calls(self) -> list[CallRecord]:
        return [c for s in self.stages for c in s.calls]

    @property
    def total_cost(self) -> float:
        """料金表で計算できた呼び出しの合計。出せなかった呼び出しは `uncosted` にある。"""
        return sum(c.cost_usd or 0.0 for c in self.calls)

    @property
    def total_usage(self) -> Usage:
        return sum((s.usage for s in self.stages), Usage())

    @property
    def cost_by_reason(self) -> dict[str, float]:
        return _by_reason(self.calls)

    @property
    def mismatches(self) -> list[CallRecord]:
        return [c for c in self.calls if c.mismatch]

    @property
    def uncosted(self) -> list[CallRecord]:
        """料金表に無いモデルで、金額を出せなかった呼び出し。"""
        return [c for c in self.calls if c.cost_usd is None]

    @property
    def reused(self) -> list[Judgment]:
        """払わずに再利用した採点役の判定 (試行ごと)。"""
        return [j for s in self.stages for g in s.gates for j in g.judges if j.reused_from is not None]


def _by_reason(calls: list[CallRecord]) -> dict[str, float]:
    totals: dict[str, float] = defaultdict(float)
    for c in calls:
        if c.cost_usd is not None:  # 金額を出せない呼び出しは 0 として足さない
            totals[c.reason] += c.cost_usd
    return {r: totals[r] for r in REASONS if r in totals}


def summarize(records: list[Record]) -> RunSummary:
    start = records[0]
    if not isinstance(start, RunStart):
        raise TypeError(f"記録の 1 行目が run_start ではありません: {start.type}")
    run = RunSummary(start.run_id, start.pipeline, start.prices, start.version, start.ts)
    stages: dict[str, StageSummary] = {}
    gates: dict[tuple[str, str], GateSummary] = {}

    def stage(name: str) -> StageSummary:
        if name not in stages:
            stages[name] = StageSummary(name, None)
            run.stages.append(stages[name])
        return stages[name]

    for r in records[1:]:
        if isinstance(r, StageRecord):
            s = stage(r.stage)  # 試行の記録は呼び出しの後に書かれるので、モデルはここで入れる
            s.model = r.model
            s.attempts = max(s.attempts, r.attempt)
            s.status = r.status
        elif isinstance(r, CallRecord):
            stage(r.stage).calls.append(r)
        elif isinstance(r, GateRecord):
            key = (r.stage, r.gate)
            if key not in gates:
                gates[key] = GateSummary(r.stage, r.gate, r.on_fail, [], [], list(r.findings), r.waive_reason)
                stage(r.stage).gates.append(gates[key])
            gates[key].verdicts.append(r.verdict)
            gates[key].findings = list(r.findings)
            if r.judge is not None:
                gates[key].judges.append(r.judge)
        elif isinstance(r, RunEnd):
            run.status, run.error = r.status, r.error
    return run


# ---------------------------------------------------------------- 書式の小物


def _width(text: str) -> int:
    return sum(2 if unicodedata.east_asian_width(ch) in "WF" else 1 for ch in text)


def _pad(text: str, width: int, right: bool = False) -> str:
    gap = " " * max(0, width - _width(text))
    return gap + text if right else text + gap


def _usd(value: float | None) -> str:
    return "?" if value is None else f"${value:,.4f}"


def _stage_usd(s: StageSummary) -> str:
    """ステージの金額。払っていなければ「—」、出せなければ「?」。"""
    if s.cost is None:
        return "?"
    return "—" if not s.calls or s.cost == 0 else _usd(s.cost)


def _total_usd(run: RunSummary) -> str:
    """合計。金額を出せない呼び出しがあれば、分かっている分の下限として「≥」を付ける。"""
    if run.uncosted:
        return f"≥ {_usd(run.total_cost)}" if run.total_cost > 0 else "?"
    return _usd(run.total_cost)


def _pct(part: float, total: float) -> str:
    if total <= 0:
        return "—"
    share = part / total
    return "<1%" if 0 < share < 0.005 else f"{share:.0%}"


def _extra_cost(run: RunSummary) -> float:
    """初回のほかに払った金額 (直し・採点のし直し・振り替え)。"""
    return sum(v for r, v in run.cost_by_reason.items() if r != "initial")


def _tokens(n: int) -> str:
    return f"{n / 1000:.1f}k" if n >= 1000 else str(n)


def _model_cell(s: StageSummary) -> str:
    if s.model is None:
        return "—"
    served = [m for m in s.served if m != s.model]
    return f"{s.model} → {', '.join(served)}" if served else s.model


def _findings_text(findings: list[Finding]) -> str:
    """指摘を読む文にする。dict は reason を先に、残りの値を「・」でつなぐ (キーの名前は出さない)。"""
    parts = []
    for f in findings:
        if isinstance(f, dict):
            rest = " · ".join(str(v) for k, v in f.items() if k != "reason")
            parts.append(f"{f['reason']}: {rest}" if "reason" in f else rest)
        else:
            parts.append(str(f))
    return " / ".join(parts) if parts else "(no details)"


def _advisory_short(j: Judgment) -> str:
    """止める権限が無い理由の短い言い方 (画像のゲートの欄に入る長さ)。"""
    if j.model_served != j.model_requested:
        return "other model"
    if j.calibration is None:
        return "uncalibrated"
    return "panel labels only" if j.calibration.source == "model_panel" else "below the bar"


def _judge_text(j: Judgment) -> str:
    """採点役の判定を 1 行に: 応えたモデル・基準の版・止める権限 (κ と件数)・再利用。"""
    if j.can_block and j.calibration is not None and j.calibration.kappa is not None:
        panel = ", model-panel labels" if j.calibration.source == "model_panel" else ""
        power = f"may block (κ {j.calibration.kappa:.2f}, {j.calibration.n} labels{panel})"
    else:
        power = f"advisory: {j.advisory_reason}"
    reused = f" · reused (from run {j.reused_from})" if j.reused_from else ""
    return f"{j.model_served} · {j.rubric} · {power}{reused}"


def _reused_text(run: RunSummary) -> str:
    saved = sum(j.saved_usd or 0.0 for j in run.reused)
    return f"Reused judge verdicts: {len(run.reused)} (saved {_usd(saved)})"


def _call_place(c: CallRecord) -> str:
    return f"{c.stage} / {c.gate}" if c.gate else c.stage


def _status_word(run: RunSummary) -> tuple[str, str]:
    """実行の状態の 1 語と、その色の役目。"""
    return {"ok": ("Passed", "ok"), "blocked": ("Stopped", "stop"), "error": ("Error", "stop")}.get(
        run.status, ("Incomplete", "stop")
    )


# ---------------------------------------------------------------- 端末の表


def render_text(run: RunSummary) -> str:
    u = run.total_usage
    lines = [
        f"gateledger  run {run.run_id}  pipeline {run.pipeline}  status {_status_word(run)[0]} ({run.status})",
        (
            f"prices {run.prices}  total {_total_usd(run)}  retries {_pct(_extra_cost(run), run.total_cost)}  "
            f"tokens in {u.input:,} · out {u.output:,} · cache read {u.cache_read:,} · write {u.cache_write:,}"
        ),
        "",
    ]
    if run.error:
        lines[1:1] = [f"Stopped because: {run.error}"]

    header = ["Stage", "Model (→ served)", "Tries", "Calls", "Input", "Output", "Cache read", "Cost"]
    rows = [
        [
            s.name,
            _model_cell(s),
            str(s.attempts),
            str(len(s.calls)),
            f"{s.usage.input:,}",
            f"{s.usage.output:,}",
            f"{s.usage.cache_read:,}",
            _stage_usd(s),
        ]
        for s in run.stages
    ]
    total_row = ["Total", "", "", str(len(run.calls)), f"{u.input:,}", f"{u.output:,}", f"{u.cache_read:,}"]
    rows.append([*total_row, _total_usd(run)])
    widths = [max(_width(row[i]) for row in [header, *rows]) for i in range(len(header))]
    right = [False, False, True, True, True, True, True, True]

    def line(row: list[str]) -> str:
        return "  ".join(_pad(cell, w, r) for cell, w, r in zip(row, widths, right, strict=True)).rstrip()

    lines += [line(header), "-" * _width(line(header))]
    lines += [line(row) for row in rows[:-1]]
    lines += ["-" * _width(line(header)), line(rows[-1]), "", "Gates"]

    all_gates = [g for s in run.stages for g in s.gates]
    if not all_gates:
        lines.append("  (none)")
    name_w = max((_width(f"{g.stage} / {g.gate}") for g in all_gates), default=0)
    for g in all_gates:
        detail = ""
        if g.final == "waived":
            detail = f"Reason: {g.waive_reason}"
        elif g.final == "fail":
            detail = f"Findings: {_findings_text(g.findings)}"
        elif g.repaired:
            detail = f"First findings: {_findings_text(g.first_findings)}"
        lines.append(
            f"  {g.mark} {_pad(f'{g.stage} / {g.gate}', name_w)}  {_pad(f'[{g.on_fail}]', 8)}  "
            f"{_pad(g.label, 20)}  {detail}".rstrip()
        )
        if g.judge is not None:
            lines.append(f"    judge {_judge_text(g.judge)}")

    lines += ["", "Cost by reason"]
    for reason, cost in run.cost_by_reason.items():
        lines.append(f"  {_pad(reason, 9)}{_pad(_usd(cost), 10, True)}  {_pad(_pct(cost, run.total_cost), 5, True)}")
    if run.reused:
        lines += ["", _reused_text(run)]

    if run.mismatches:
        lines += ["", f"Requested and served model differ ({len(run.mismatches)})"]
        for c in run.mismatches:
            lines.append(
                f"  {_call_place(c)} (try {c.attempt}): asked for {c.model_requested}, {c.model_served} answered."
                " Cost uses the served model's price"
            )
    if run.uncosted:
        lines += ["", f"Calls without a cost: the model is not in the price table ({len(run.uncosted)})"]
        lines += [f"  {c.stage}: {c.model_served}" for c in run.uncosted]
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------- SVG (README に貼る 1 枚)

# 欧文を先に並べ、日本語はその後ろのフォントで出す。識別子 (ステージ・モデル・ゲート・実行の ID) は等幅。
# GitHub の README は外のフォントを読めないので、各 OS に入っている物だけを並べる。
_SANS = (
    '-apple-system,"Segoe UI","Helvetica Neue","Noto Sans","Liberation Sans",Arial,'
    '"Hiragino Sans","Noto Sans JP","Noto Sans CJK JP","Yu Gothic UI",Meiryo,sans-serif'
)
_MONO = 'ui-monospace,"SF Mono","Cascadia Mono",Consolas,"Liberation Mono",Menlo,monospace'

# 色は 3 つの役目だけ: 余分に払った金額と注意 (橙)・通過 (緑、状態の 1 語だけ)・停止 (赤)。
# ほかは墨と灰色。色には必ず記号か言葉を添える。
_SVG_STYLE = f"""
.bg{{fill:#ffffff;stroke:#d9d9d9}}.rule{{stroke:#d9d9d9}}.track{{fill:#e6e6e6}}
.t1{{fill:#191919}}.t2{{fill:#5c5c5c}}.ok{{fill:#1a7f37}}.warn{{fill:#bc4c00}}.stop{{fill:#cf222e}}
.b-initial{{fill:#3d3d3d}}.b-repair{{fill:#d9480f}}.b-rejudge{{fill:#9a3412}}.b-fallback{{fill:#f59e6b}}
.gap,.knock{{stroke:#ffffff}}.dot{{fill:#ffffff}}.quiet{{stroke:#5c5c5c}}
text{{font-family:{_SANS};font-variant-numeric:tabular-nums}}.mono{{font-family:{_MONO}}}
@media (prefers-color-scheme:dark){{
.bg{{fill:#161616;stroke:#333333}}.rule{{stroke:#333333}}.track{{fill:#2e2e2e}}
.t1{{fill:#ededed}}.t2{{fill:#a3a3a3}}.ok{{fill:#3fb950}}.warn{{fill:#f0883e}}.stop{{fill:#f85149}}
.b-initial{{fill:#6b6b6b}}.b-repair{{fill:#f0883e}}.b-rejudge{{fill:#ffb77a}}.b-fallback{{fill:#b4541c}}
.gap,.knock{{stroke:#161616}}.dot{{fill:#161616}}.quiet{{stroke:#a3a3a3}}}}
"""

_W = 800  # 画像の幅。README の本文 (約 830px) で 1 倍前後になる
_PAD = 32
_TONE_CLASS = {"good": "t2", "neutral": "t2", "warning": "warn", "critical": "stop"}


def _x(text: object) -> str:
    return escape(str(text), quote=True)


def _text_w(text: str, size: float, em: float = 0.6) -> float:
    """字の幅の見積もり。全角は 1em、ほかは em (等幅は 0.6、太字の欧文は 0.7 ほど)。"""
    return size * sum(1.0 if unicodedata.east_asian_width(ch) in "WF" else em for ch in text)


def _fit(text: str, px: float, size: float, em: float = 0.6) -> str:
    """幅 px に収まるよう末尾を「…」で省く。"""
    if _text_w(text, size, em) <= px:
        return text
    while text and _text_w(text + "…", size, em) > px:
        text = text[:-1]
    return text + "…"


_LATIN_EM = 0.54  # 比例の欧文 (sans) の 1 字の幅の見積もり。数字と小文字の平均より少し広め


def _pack(parts: list[str], px: float, size: float, max_lines: int = 3) -> list[str]:
    """短い句を「 · 」でつなぎ、幅 px で折る。"""
    lines: list[str] = []
    for part in parts:
        joined = f"{lines[-1]} · {part}" if lines else part
        if lines and _text_w(joined, size, _LATIN_EM) <= px:
            lines[-1] = joined
        else:
            lines.append(part)
    return [_fit(line, px, size, _LATIN_EM) for line in lines[:max_lines]]


def _icon(cx: float, cy: float, g: GateSummary) -> str:
    """ゲートの記号。塗るのは注意 (橙) と停止 (赤) だけで、中の記号は地の色で抜く。"""
    line = 'fill="none" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"'
    check = f"M{cx - 3:.1f} {cy:.1f} L{cx - 0.8:.1f} {cy + 2.2:.1f} L{cx + 3:.1f} {cy - 2.2:.1f}"
    if g.tone == "good":
        return f'<path d="{check}" class="quiet" {line}/>'
    if g.tone == "neutral":
        return f'<path d="M{cx - 3:.1f} {cy:.1f} L{cx + 3:.1f} {cy:.1f}" class="quiet" {line}/>'
    circle = f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="6.5" class="{_TONE_CLASS[g.tone]}"/>'
    if g.repaired:
        return circle + f'<path d="{check}" class="knock" {line}/>'
    if g.tone == "warning":
        return (
            circle
            + f'<path d="M{cx:.1f} {cy - 3:.1f} L{cx:.1f} {cy + 0.6:.1f}" class="knock" {line}/>'
            + f'<circle cx="{cx:.1f}" cy="{cy + 2.9:.1f}" r="0.95" class="dot"/>'
        )
    cross = f"M{cx - 2.4:.1f} {cy - 2.4:.1f} L{cx + 2.4:.1f} {cy + 2.4:.1f} M{cx + 2.4:.1f} {cy - 2.4:.1f} L{cx - 2.4:.1f} {cy + 2.4:.1f}"
    return circle + f'<path d="{cross}" class="knock" {line}/>'


def _bar(x: float, y: float, width: float, height: float, parts: dict[str, float], total: float) -> str:
    """理由別の積み上げ棒。区切りと区切りの間にだけ、地の色の隙間 2px を入れる。"""
    out = [f'<rect x="{x}" y="{y}" width="{width}" height="{height}" rx="2" class="track"/>']
    if total <= 0:
        return out[0]
    shown = [(r, v) for r, v in parts.items() if v > 0]
    widths = [max(2.0, width * v / total) for _, v in shown]
    scale = width / sum(widths) if sum(widths) > width else 1.0
    cursor = x
    for i, ((reason, cost), w) in enumerate(zip(shown, widths, strict=True)):
        w *= scale
        out.append(
            f'<rect x="{cursor:.2f}" y="{y}" width="{w:.2f}" height="{height}" rx="2" class="b-{reason}">'
            f"<title>{_x(REASON_LABELS[reason])} {_usd(cost)}</title></rect>"
        )
        cursor += w
        if i < len(shown) - 1:
            out.append(
                f'<line x1="{cursor:.2f}" y1="{y}" x2="{cursor:.2f}" y2="{y + height}" class="gap" stroke-width="2"/>'
            )
    return "".join(out)


def _bar_labels(x: float, y: float, width: float, parts: dict[str, float], total: float) -> str:
    """棒の下に、各区切りの左端にそろえて名前と金額を書く。重なる時は右端から詰める。"""
    labels: list[tuple[str, str]] = []  # (文字, 理由)
    lefts: list[float] = []
    cursor = x
    for reason, cost in parts.items():
        if cost <= 0:
            continue
        labels.append((f"{REASON_LABELS[reason]} {_usd(cost)}", reason))
        lefts.append(cursor)
        cursor += width * cost / total
    limit = x + width
    for i in range(len(labels) - 1, -1, -1):  # 右端から詰める。自分の右隣の名前に重ならないようにする
        lefts[i] = min(lefts[i], limit - _text_w(labels[i][0], 13, 0.62))
        limit = lefts[i] - 16
    out = []
    for lx, (label, reason) in zip(lefts, labels, strict=True):
        cls = "t2" if reason == "initial" else "warn"
        out.append(f'<text x="{lx:.1f}" y="{y}" font-size="13" class="{cls}">{_x(label)}</text>')
    return "".join(out)


def _summary_columns(run: RunSummary) -> list[tuple[str, str, str, list[tuple[str, str]]]]:
    """上の段の 3 列: (見出し, 数字, 数字の色, [(添え書き, 色)])。"""
    word, word_cls = _status_word(run)
    gates = [g for s in run.stages for g in s.gates]
    first: list[tuple[str, str]] = []
    if run.status == "blocked":
        stop = next((g for g in gates if g.final == "fail" and g.effective_on_fail == "block"), None)
        if stop is not None:
            first.append((f"stopped at {stop.stage} / {stop.gate}", "stop"))
    elif run.status == "error":
        broken = next((s.name for s in run.stages if s.status == "error"), None)
        first += [(f"exception in {broken}" if broken else "ended with an exception", "stop"), (str(run.error), "stop")]
    elif run.status != "ok":
        first.append(("no end record", "stop"))
    passed = sum(g.final == "pass" for g in gates)
    repaired = sum(g.repaired for g in gates)
    counts = [f"{len(gates)} gates" if gates else "no gates"]
    if passed:
        counts.append(f"{passed} passed" + (f" ({repaired} repaired)" if repaired else ""))
    for kind, label in (
        ("record", "recorded"),
        ("advisory", "advisory"),
        ("repair", "after repair"),
        ("block", "stopped"),
    ):
        n = sum(g.final == "fail" and g.effective_on_fail == kind for g in gates)
        if n:
            counts.append(f"{n} failed ({label})")
    waived = sum(g.final == "waived" for g in gates)
    if waived:
        counts.append(f"{waived} waived")
    col_w = 224
    run_lines = [(_fit(t, col_w, 13, _LATIN_EM), c) for t, c in first]
    run_lines += [(t, "t2") for t in _pack(counts, col_w, 13, max_lines=3 - len(run_lines))]

    u = run.total_usage
    cost_lines = [
        (f"in {_tokens(u.input)} · out {_tokens(u.output)}", "t2"),
        (f"cache read {_tokens(u.cache_read)} · write {_tokens(u.cache_write)}", "t2"),
    ]
    if run.uncosted:
        cost_lines.append((f"{len(run.uncosted)} calls without a cost", "warn"))

    total, extra = run.total_cost, _extra_cost(run)
    fixed = [s.name for s in run.stages if s.attempts > 1]
    retry_lines = [(f"{_usd(extra)} / {_usd(total)}" if extra > 0 else "no retries", "t2")]
    if fixed:
        retry_lines.append((_fit("retried " + ", ".join(fixed), col_w, 13, _LATIN_EM), "t2"))
    return [
        ("Run", word, word_cls, run_lines),
        ("Total", _total_usd(run), "t1", cost_lines),
        ("Retries", _pct(extra, total), "warn" if extra > 0 else "t1", retry_lines),
    ]


def render_svg(run: RunSummary) -> str:
    """README に貼る 1 枚。上から「3 つの数字 → 金額の内訳の棒 → ステージの台帳」。"""
    W, P = _W, _PAD
    right = W - P
    total = run.total_cost
    o: list[str] = []

    # 見出し: パイプライン名・実行の ID・料金表 / 右端に gateledger
    name = _fit(run.pipeline, 280, 15)
    id_x = P + _text_w(name, 15) + 12
    o.append(f'<text x="{P}" y="48" font-size="15" font-weight="600" class="t1 mono">{_x(name)}</text>')
    o.append(
        f'<text x="{id_x:.1f}" y="48" font-size="13" class="t2"><tspan class="mono">{_x(run.run_id)}</tspan>'
        f" · prices {_x(run.prices)}</text>"
    )
    o.append(f'<text x="{right}" y="48" font-size="13" text-anchor="end" class="t2">gateledger</text>')
    o.append(f'<line x1="{P}" y1="64.5" x2="{right}" y2="64.5" class="rule"/>')

    # 3 つの数字
    columns = _summary_columns(run)
    n_lines = max(len(c[3]) for c in columns)
    last_sub = 170 + 18 * (n_lines - 1)
    for k, (heading, value, cls, subs) in enumerate(columns):
        cx = P + k * 256
        if k:
            o.append(f'<line x1="{cx - 15.5}" y1="78" x2="{cx - 15.5}" y2="{last_sub + 8}" class="rule"/>')
        size = min(44.0, 224 / max(1.0, _text_w(value, 1, 0.7)))  # 長い時だけ縮める
        o.append(f'<text x="{cx}" y="96" font-size="20" font-weight="600" class="t2">{_x(heading)}</text>')
        o.append(f'<text x="{cx}" y="146" font-size="{size:.1f}" font-weight="700" class="{cls}">{_x(value)}</text>')
        for j, (text, sub_cls) in enumerate(subs):
            o.append(f'<text x="{cx}" y="{170 + 18 * j}" font-size="13" class="{sub_cls}">{_x(text)}</text>')

    # 金額の内訳の棒
    bar_y = last_sub + 26
    o.append(_bar(P, bar_y, right - P, 12, run.cost_by_reason, total))
    o.append(_bar_labels(P, bar_y + 32, right - P, run.cost_by_reason, total))

    # ステージの台帳
    head_y = bar_y + 72
    o.append(f'<text x="{P + 28}" y="{head_y}" font-size="12" class="t2">Stage · model</text>')
    o.append(f'<text x="334" y="{head_y}" font-size="12" class="t2">Gates</text>')
    o.append(f'<text x="{right}" y="{head_y}" font-size="12" text-anchor="end" class="t2">Cost</text>')
    top = head_y + 10.5
    for i, s in enumerate(run.stages):
        o.append(f'<line x1="{P}" y1="{top}" x2="{right}" y2="{top}" class="rule"/>')
        y = top + 22
        o.append(f'<text x="{P}" y="{y}" font-size="12" class="t2 mono">{i + 1:02d}</text>')
        o.append(
            f'<text x="{P + 28}" y="{y}" font-size="14" font-weight="600" class="t1 mono">'
            f"{_x(_fit(s.name, 236, 14))}</text>"
        )
        model = _x(_fit(s.model, 236, 12.5)) if s.model else "no LLM"
        o.append(f'<text x="{P + 28}" y="{y + 18}" font-size="12.5" class="t2 mono">{model}</text>')
        left_last = y + 18
        if s.mismatched:
            served = ", ".join(m for m in s.served if m != s.model)
            o.append(
                f'<text x="{P + 28}" y="{y + 36}" font-size="12.5" font-weight="600" class="warn">→ served by '
                f'<tspan class="mono">{_x(_fit(served, 160, 12.5))}</tspan></text>'
            )
            left_last = y + 36

        rows: list[str] = []
        for g in s.gates:
            gy = y + 22 * len(rows)
            rows.append(
                f"<g><title>{_x(g.gate)}: {_x(g.label)} (on fail: {_x(g.on_fail)})"
                f"{_x(f'. Not stopped because: {g.judge.advisory_reason}') if g.effective_on_fail == 'advisory' and g.judge else ''}</title>{_icon(322, gy - 4.5, g)}"
                f'<text x="334" y="{gy}" font-size="13" class="t1 mono">{_x(_fit(g.gate, 156, 13))}</text>'
                f'<text x="500" y="{gy}" font-size="12.5" class="{_TONE_CLASS[g.tone]}">{_x(g.label)}</text></g>'
            )
        if s.status == "error":
            rows.append(
                f'<text x="334" y="{y + 22 * len(rows)}" font-size="12.5" class="stop">raised an exception</text>'
            )
        if not rows:
            rows.append(f'<text x="334" y="{y}" font-size="13" class="t2">—</text>')
        o.extend(rows)
        right_last = y + 22 * (len(rows) - 1)

        cost = s.cost
        if cost and total > 0:  # 小さい棒: 全体に占める割合。中を初回と、それ以外に分ける
            o.append(_bar(636, y - 9, 60, 6, s.cost_by_reason, total))
        o.append(
            f'<text x="{right}" y="{y}" font-size="14" font-weight="600" text-anchor="end" class="t1">'
            f"{_stage_usd(s)}</text>"
        )
        top = max(left_last, right_last) + 14.5

    height = int(top + 14)
    word = _status_word(run)[0]
    desc = (
        f"Run {run.run_id} of {run.pipeline}. {word}. Total {_total_usd(run)}, of which retries "
        f"{_pct(_extra_cost(run), total)}. Cost and gate results for {len(run.stages)} stages."
    )
    frame = [
        (
            f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{height}" '
            f'viewBox="0 0 {W} {height}" role="img" aria-labelledby="title desc">'
        ),
        f'<title id="title">gateledger run report: {_x(run.pipeline)} ({_x(run.run_id)})</title>',
        f'<desc id="desc">{_x(desc)}</desc>',
        f"<style>{_SVG_STYLE}</style>",
        f'<rect x="0.5" y="0.5" width="{W - 1}" height="{height - 1}" rx="8" class="bg"/>',
    ]
    return "\n".join([*frame, *o, "</svg>"]) + "\n"


# ---------------------------------------------------------------- HTML (表つきの 1 枚)

_HTML_STYLE = f"""
:root{{--bg:#ffffff;--text:#191919;--muted:#5c5c5c;--rule:#d9d9d9;--head:#f6f6f6;--warn:#bc4c00;--stop:#cf222e}}
@media (prefers-color-scheme:dark){{:root:not([data-theme="light"]){{--bg:#161616;--text:#ededed;--muted:#a3a3a3;
--rule:#333333;--head:#1f1f1f;--warn:#f0883e;--stop:#f85149}}}}
:root[data-theme="dark"]{{--bg:#161616;--text:#ededed;--muted:#a3a3a3;--rule:#333333;--head:#1f1f1f;--warn:#f0883e;
--stop:#f85149}}
body{{margin:0;background:var(--bg);color:var(--text);font:14px/1.6 {_SANS}}}
main{{max-width:1040px;margin:0 auto;padding:24px 16px 48px}}
h1{{position:absolute;width:1px;height:1px;overflow:hidden;clip:rect(0 0 0 0);white-space:nowrap}}
svg{{width:100%;max-width:800px;height:auto;display:block}}
h2{{font-size:15px;margin:32px 0 8px}}
.scroll{{overflow-x:auto}}.scroll:focus-visible{{outline:2px solid var(--text);outline-offset:2px}}
table{{border-collapse:collapse;width:100%;font-variant-numeric:tabular-nums}}
th,td{{padding:6px 10px;border-bottom:1px solid var(--rule);text-align:left;white-space:nowrap;vertical-align:top}}
th{{background:var(--head);font-weight:600;color:var(--muted)}}
td.n{{text-align:right}}td.wrap{{white-space:normal;min-width:14em}}
td.mono{{font-family:{_MONO};font-size:13px}}.warn{{color:var(--warn)}}.stop{{color:var(--stop)}}
.reason{{margin:12px 0 0;overflow-wrap:anywhere}}
"""

Cell = str | tuple[str, str]  # 文字か (文字, class)


def _table(
    label: str, header: list[str], rows: list[list[Cell]], numeric: set[int], wrap: frozenset[int] = frozenset()
) -> str:
    def td(i: int, cell: Cell) -> str:
        text, cls = cell if isinstance(cell, tuple) else (cell, "")
        classes = " ".join(c for c in (cls, "n" if i in numeric else "", "wrap" if i in wrap else "") if c)
        return f'<td class="{classes}">{_x(text)}</td>' if classes else f"<td>{_x(text)}</td>"

    head = "".join(f"<th>{_x(h)}</th>" for h in header)
    body = "".join("<tr>" + "".join(td(i, c) for i, c in enumerate(r)) + "</tr>" for r in rows)
    return (
        f'<div class="scroll" tabindex="0" role="region" aria-label="{_x(label)}">'
        f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>"
    )


def render_html(run: RunSummary) -> str:
    all_gates = [g for s in run.stages for g in s.gates]
    with_judge = any(g.judge for g in all_gates)  # 採点役が無い実行では列を出さない
    gates: list[list[Cell]] = []
    for g in all_gates:
        row: list[Cell] = [
            (f"{g.mark} {g.label}", {"warning": "warn", "critical": "stop"}.get(g.tone, "")),
            (g.stage, "mono"),
            (g.gate, "mono"),
            (g.on_fail, "mono"),
            " → ".join(VERDICT_LABELS[v] for v in g.verdicts),
            g.waive_reason or (_findings_text(g.first_findings) if "fail" in g.verdicts else ""),
        ]
        gates.append([*row, _judge_text(g.judge) if g.judge else ""] if with_judge else row)
    show_time = any(c.latency_ms for c in run.calls)  # 偽物の LLM などで全部 0 の時は列を出さない
    calls: list[list[Cell]] = []
    for c in run.calls:
        row = [
            (_call_place(c), "mono"),
            str(c.attempt),
            REASON_LABELS[c.reason],
            (c.model_requested, "mono"),
            (c.model_served + (" (mismatch)" if c.mismatch else ""), "mono warn" if c.mismatch else "mono"),
            f"{c.usage.input:,}",
            f"{c.usage.output:,}",
            f"{c.usage.cache_read:,}",
            _usd(c.cost_usd),
        ]
        calls.append([*row, f"{c.latency_ms:,} ms"] if show_time else row)
    call_head = ["Stage", "Try", "Reason", "Requested model", "Served model", "Input", "Output", "Cache read", "Cost"]
    reasons: list[list[Cell]] = [[r, _usd(v), _pct(v, run.total_cost)] for r, v in run.cost_by_reason.items()]
    parts = [
        "<!doctype html>",
        '<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">',
        f"<title>{_x(run.pipeline)} run report</title><style>{_HTML_STYLE}</style></head>",
        f"<body><main><h1>{_x(run.pipeline)} run report ({_x(run.run_id)})</h1>",
        render_svg(run),
        *([f'<p class="stop reason">Stopped because: {_x(run.error)}</p>'] if run.error else []),
        "<h2>Gates</h2>",
        (
            _table(
                "Gates",
                ["Result", "Stage", "Gate", "On fail", "Verdict per try", "Findings or waiver reason"]
                + (["Judge"] if with_judge else []),
                gates,
                set(),
                wrap=frozenset({5, 6}),
            )
            if gates
            else "<p>No gates</p>"
        ),
        "<h2>Calls</h2>",
        _table(
            "Calls",
            call_head + (["Time"] if show_time else []),
            calls,
            {1, 5, 6, 7, 8, 9},
        ),
        "<h2>Cost by reason</h2>",
        _table("Cost by reason", ["Reason", "Cost", "Share"], reasons, {1, 2}),
        *([f"<p>{_x(_reused_text(run))}</p>"] if run.reused else []),
        "</main></body></html>",
    ]
    return "\n".join(parts) + "\n"
