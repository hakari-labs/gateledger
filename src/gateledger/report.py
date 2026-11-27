"""1 回の実行のレポート。ステージごとのトークン・金額・ゲートの合否と、理由別の金額を出す。

出し方は 3 つ: 端末の表 (render_text)・README に貼る画像 (render_svg)・表つきの頁 (render_html)。
"""

from __future__ import annotations

import unicodedata
from collections import defaultdict
from dataclasses import dataclass, field
from html import escape

from .prices import Usage
from .records import REASONS, CallRecord, GateRecord, Record, RunEnd, RunStart, StageRecord

REASON_LABELS = {"initial": "初回", "repair": "直し", "rejudge": "採点のし直し", "fallback": "振り替え"}


# ---------------------------------------------------------------- 集計


@dataclass
class GateSummary:
    stage: str
    gate: str
    on_fail: str
    verdicts: list[str]  # 試行の順
    findings: list  # 最後の試行の指摘
    first_findings: list  # 1 回目の指摘 (直して合格した時に見せる)
    waive_reason: str | None

    @property
    def final(self) -> str:
        return self.verdicts[-1]

    @property
    def tone(self) -> str:
        """good / warning / critical / neutral。色は必ず記号と言葉を添えて使う。"""
        if self.final == "pass":
            return "good"
        if self.final == "waived":
            return "neutral"
        return "warning" if self.on_fail == "record" else "critical"

    @property
    def label(self) -> str:
        if self.final == "waived":
            return "免除"
        if self.final == "pass":
            return "直して合格" if "fail" in self.verdicts else "合格"
        if self.on_fail == "block":
            return "不合格・停止"
        if self.on_fail == "repair":
            return "直しても不合格" if len(self.verdicts) > 1 else "不合格"
        return "不合格・記録のみ"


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
    def cost(self) -> float:
        return sum(c.cost_usd or 0.0 for c in self.calls)

    @property
    def cost_by_reason(self) -> dict[str, float]:
        return _by_reason(self.calls)

    @property
    def served(self) -> list[str]:
        return list(dict.fromkeys(c.model_served for c in self.calls))

    @property
    def mismatched(self) -> bool:
        return any(c.mismatch for c in self.calls)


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
        return sum(s.cost for s in self.stages)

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


def _by_reason(calls: list[CallRecord]) -> dict[str, float]:
    totals: dict[str, float] = defaultdict(float)
    for c in calls:
        totals[c.reason] += c.cost_usd or 0.0
    return {r: totals[r] for r in REASONS if r in totals}


def summarize(records: list[Record]) -> RunSummary:
    start = records[0]
    if not isinstance(start, RunStart):
        raise ValueError("記録の 1 行目が run_start ではありません")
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
        elif isinstance(r, RunEnd):
            run.status, run.error = r.status, r.error
    return run


# ---------------------------------------------------------------- 端末の表


def _width(text: str) -> int:
    return sum(2 if unicodedata.east_asian_width(ch) in "WF" else 1 for ch in text)


def _pad(text: str, width: int, right: bool = False) -> str:
    gap = " " * max(0, width - _width(text))
    return gap + text if right else text + gap


def _usd(value: float | None) -> str:
    return "?" if value is None else f"${value:,.4f}"


def _model_cell(s: StageSummary) -> str:
    if s.model is None:
        return "—"
    served = [m for m in s.served if m != s.model]
    return f"{s.model} → {', '.join(served)}" if served else s.model


GATE_MARK = {"good": "✓", "warning": "!", "critical": "✗", "neutral": "–"}


def render_text(run: RunSummary) -> str:
    u = run.total_usage
    lines = [
        f"gateledger  実行 {run.run_id}  パイプライン {run.pipeline}  状態 {run.status}",
        f"料金表 {run.prices}  合計 {_usd(run.total_cost)}  "
        f"トークン 入力 {u.input:,} / 出力 {u.output:,} / キャッシュ読 {u.cache_read:,} / キャッシュ書 {u.cache_write:,}",
        "",
    ]
    if run.error:
        lines[1:1] = [f"止まった理由: {run.error}"]

    header = ["ステージ", "モデル (→ 応えたモデル)", "試行", "呼出", "入力", "出力", "キャッシュ読", "金額"]
    rows = [
        [s.name, _model_cell(s), str(s.attempts), str(len(s.calls)), f"{s.usage.input:,}",
         f"{s.usage.output:,}", f"{s.usage.cache_read:,}", _usd(s.cost)]
        for s in run.stages
    ]
    rows.append(["合計", "", "", str(len(run.calls)), f"{u.input:,}", f"{u.output:,}",
                 f"{u.cache_read:,}", _usd(run.total_cost)])
    widths = [max(_width(row[i]) for row in [header, *rows]) for i in range(len(header))]
    right = [False, False, True, True, True, True, True, True]

    def line(row: list[str]) -> str:
        return "  ".join(_pad(cell, w, r) for cell, w, r in zip(row, widths, right, strict=True)).rstrip()

    lines += [line(header), "-" * _width(line(header))]
    lines += [line(row) for row in rows[:-1]]
    lines += ["-" * _width(line(header)), line(rows[-1]), "", "ゲート"]

    all_gates = [g for s in run.stages for g in s.gates]
    if not all_gates:
        lines.append("  (なし)")
    name_w = max((_width(f"{g.stage} / {g.gate}") for g in all_gates), default=0)
    for g in all_gates:
        detail = ""
        if g.final == "waived":
            detail = f"理由: {g.waive_reason}"
        elif g.final == "fail":
            detail = f"指摘: {_findings_text(g.findings)}"
        elif g.label == "直して合格":
            detail = f"1 回目の指摘: {_findings_text(g.first_findings)}"
        lines.append(
            f"  {GATE_MARK[g.tone]} {_pad(f'{g.stage} / {g.gate}', name_w)}  {_pad(f'[{g.on_fail}]', 8)}  "
            f"{_pad(g.label, 16)}  {detail}".rstrip()
        )

    lines += ["", "理由別の金額"]
    total = run.total_cost or 1.0
    for reason, cost in run.cost_by_reason.items():
        lines.append(f"  {_pad(reason, 9)}{_pad(REASON_LABELS[reason], 14)}{_pad(_usd(cost), 10, True)}"
                     f"  {cost / total:6.1%}")

    if run.mismatches:
        lines += ["", f"頼んだモデルと応えたモデルの食い違い ({len(run.mismatches)} 件)"]
        for c in run.mismatches:
            lines.append(f"  {c.stage} (試行 {c.attempt}): {c.model_requested} を頼み、{c.model_served} が応えた"
                         "。金額は応えたモデルの単価で計算")
    if run.uncosted:
        lines += ["", f"料金表に無いモデルで金額を出せなかった呼び出し ({len(run.uncosted)} 件)"]
        lines += [f"  {c.stage}: {c.model_served}" for c in run.uncosted]
    return "\n".join(lines) + "\n"


def _findings_text(findings: list) -> str:
    parts = []
    for f in findings:
        if isinstance(f, dict):
            parts.append(", ".join(f"{k}={v}" for k, v in f.items()))
        else:
            parts.append(str(f))
    return " / ".join(parts) if parts else "(指摘の中身なし)"


# ---------------------------------------------------------------- SVG (README に貼る 1 枚)

# 色の役割。系列の色は理由ごとに固定 (順位で塗り替えない)。状態の色は記号と言葉を必ず添える。
_SVG_STYLE = """
.bg{fill:#ffffff}.card{fill:#f7f7f7;stroke:#e2e2e2}.track{fill:#e6e6e6}
.t1{fill:#191919}.t2{fill:#666666}.rule{stroke:#e2e2e2}.arrow{stroke:#9c9c9c}
.r-initial{fill:#257de0}.r-repair{fill:#f47230}.r-rejudge{fill:#00b894}.r-fallback{fill:#f2a600}
.good{fill:#0aac23}.warning{fill:#fbb315}.critical{fill:#dc3c3d}.neutral{fill:#9c9c9c}
.glyph{fill:#ffffff}.glyph-dark{fill:#191919}.gap{stroke:#ffffff}
text{font-family:"Hiragino Sans","Noto Sans JP","Yu Gothic UI",system-ui,sans-serif;font-variant-numeric:tabular-nums}
@media (prefers-color-scheme:dark){
.bg{fill:#191919}.card{fill:#222222;stroke:#383838}.track{fill:#383838}
.t1{fill:#efefef}.t2{fill:#9c9c9c}.rule{stroke:#383838}.arrow{stroke:#666666}
.r-initial{fill:#338ced}.r-repair{fill:#e76624}.r-rejudge{fill:#00a888}.r-fallback{fill:#d28e05}
.gap{stroke:#191919}}
"""


def _x(text: object) -> str:
    return escape(str(text), quote=True)


def _fit(text: str, px: float, size: float) -> str:
    """幅 px に収まるよう末尾を省く。英数字は 0.6em、全角は 1em と見積もる。"""
    limit = px / size
    used = 0.0
    for i, ch in enumerate(text):
        used += 1.0 if unicodedata.east_asian_width(ch) in "WF" else 0.6
        if used > limit:
            return text[: max(0, i - 1)] + "…"
    return text


def _tokens(n: int) -> str:
    return f"{n / 1000:.1f}k" if n >= 1000 else str(n)


def _gate_icon(cx: float, cy: float, tone: str) -> str:
    glyph = GATE_MARK[tone]
    glyph_cls = "glyph-dark" if tone == "warning" else "glyph"
    return (f'<circle cx="{cx}" cy="{cy}" r="7" class="{tone}"/>'
            f'<text x="{cx}" y="{cy + 3.5}" font-size="10" font-weight="700" text-anchor="middle" '
            f'class="{glyph_cls}">{glyph}</text>')


def _reason_bar(x: float, y: float, width: float, height: float, parts: dict[str, float], total: float) -> str:
    """理由別の積み上げ棒。分かれ目に 2px の隙間を入れ、両端だけ丸める。"""
    out = [f'<rect x="{x}" y="{y}" width="{width}" height="{height}" rx="{height / 2}" class="track"/>']
    if total <= 0:
        return "".join(out)
    clip = f"clip-{abs(hash((x, y, width))) % 10**8}"
    out.append(f'<clipPath id="{clip}"><rect x="{x}" y="{y}" width="{width}" height="{height}" '
               f'rx="{height / 2}"/></clipPath><g clip-path="url(#{clip})">')
    cursor = x
    for reason, cost in parts.items():
        w = width * cost / total
        out.append(f'<rect x="{cursor:.2f}" y="{y}" width="{w:.2f}" height="{height}" class="r-{reason}">'
                   f'<title>{_x(REASON_LABELS[reason])} {_usd(cost)}</title></rect>')
        cursor += w
        if cursor < x + width - 0.5:
            out.append(f'<line x1="{cursor:.2f}" y1="{y}" x2="{cursor:.2f}" y2="{y + height}" '
                       f'class="gap" stroke-width="2"/>')
    out.append("</g>")
    return "".join(out)


def render_svg(run: RunSummary, width: int = 960) -> str:
    pad, gap = 32, 30
    n = max(1, len(run.stages))
    card_w = (width - 2 * pad - gap * (n - 1)) / n
    max_gates = max((len(s.gates) for s in run.stages), default=0)
    card_top, card_h = 112, 208 + 38 * max(1, max_gates)
    legend_top = card_top + card_h + 40
    height = legend_top + 96
    total = run.total_cost
    u = run.total_usage
    o: list[str] = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}" role="img" aria-labelledby="title desc">',
        f'<title id="title">gateledger レポート: {_x(run.pipeline)} ({_x(run.run_id)})</title>',
        f'<desc id="desc">ステージごとのトークン・金額・ゲートの合否。合計 {_usd(total)}。</desc>',
        f"<style>{_SVG_STYLE}</style>",
        f'<rect width="{width}" height="{height}" class="bg"/>',
        # 見出し
        f'<text x="{pad}" y="40" font-size="12" letter-spacing="0.08em" class="t2">GATELEDGER · 実行のレポート</text>',
        f'<text x="{pad}" y="70" font-size="24" font-weight="700" class="t1">{_x(run.pipeline)}</text>',
        f'<text x="{pad}" y="92" font-size="12" class="t2">実行 {_x(run.run_id)} · 状態 {_x(run.status)} · '
        f'料金表 {_x(run.prices)}</text>',
        f'<text x="{width - pad}" y="68" font-size="32" font-weight="700" text-anchor="end" class="t1">'
        f"{_usd(total)}</text>",
        f'<text x="{width - pad}" y="92" font-size="12" text-anchor="end" class="t2">'
        f"合計 (USD) · 入力 {_tokens(u.input)} / 出力 {_tokens(u.output)} / キャッシュ読 {_tokens(u.cache_read)}</text>",
    ]

    for i, s in enumerate(run.stages):
        x = pad + i * (card_w + gap)
        ix, iw = x + 16, card_w - 32
        o.append(f'<rect x="{x:.1f}" y="{card_top}" width="{card_w:.1f}" height="{card_h}" rx="10" class="card"/>')
        if i:  # 前のステージから流れる矢印
            ax = x - gap / 2
            ay = card_top + 40
            o.append(f'<path d="M{ax - 5} {ay - 6} L{ax + 3} {ay} L{ax - 5} {ay + 6}" fill="none" '
                     f'stroke-width="2" stroke-linecap="round" stroke-linejoin="round" class="arrow"/>')
        y = card_top + 30
        o.append(f'<text x="{ix:.1f}" y="{y}" font-size="11" class="t2">{i + 1:02d}</text>'
                 f'<text x="{ix + 24:.1f}" y="{y}" font-size="15" font-weight="700" class="t1">'
                 f"{_x(_fit(s.name, iw - 24, 15))}</text>")
        y += 22
        if s.model is None:
            o.append(f'<text x="{ix:.1f}" y="{y}" font-size="11.5" class="t2">LLM なし</text>')
        elif s.mismatched:
            served = ", ".join(m for m in s.served if m != s.model)
            o.append(f'<text x="{ix:.1f}" y="{y}" font-size="11.5" class="t2">'
                     f'<tspan>{_x(_fit("頼んだ " + s.model, iw, 11.5))}</tspan></text>')
            o.append(_gate_icon(ix + 6, y + 13, "warning"))
            o.append(f'<text x="{ix + 18:.1f}" y="{y + 17}" font-size="11.5" font-weight="700" class="t1">'
                     f"{_x(_fit('応えた ' + served, iw - 18, 11.5))}</text>")
        else:
            o.append(f'<text x="{ix:.1f}" y="{y}" font-size="11.5" class="t2">{_x(_fit(s.model, iw, 11.5))}</text>')
        y = card_top + 104
        o.append(f'<text x="{ix:.1f}" y="{y}" font-size="24" font-weight="700" class="t1">{_usd(s.cost)}</text>')
        y += 14
        o.append(_reason_bar(ix, y, iw, 8, s.cost_by_reason, total))
        share = s.cost / total if total else 0.0
        y += 24
        o.append(f'<text x="{ix:.1f}" y="{y}" font-size="11.5" class="t2">全体の {share:.0%}'
                 f'{" · 試行 " + str(s.attempts) + " 回" if s.attempts > 1 else ""}</text>')
        y += 18
        su = s.usage
        o.append(f'<text x="{ix:.1f}" y="{y}" font-size="11.5" class="t2">入力 {_tokens(su.input)} · '
                 f"出力 {_tokens(su.output)}</text>")
        y += 16
        o.append(f'<text x="{ix:.1f}" y="{y}" font-size="11.5" class="t2">キャッシュ読 {_tokens(su.cache_read)} · '
                 f"書 {_tokens(su.cache_write)}</text>")
        y += 14
        o.append(f'<line x1="{ix:.1f}" y1="{y}" x2="{ix + iw:.1f}" y2="{y}" class="rule"/>')
        y += 20
        if not s.gates:
            o.append(f'<text x="{ix:.1f}" y="{y + 4}" font-size="11.5" class="t2">ゲートなし</text>')
        for g in s.gates:  # 1 つのゲートに 2 行: 記号と名前 / 結果と落ちた時の扱い
            o.append(f"<g><title>{_x(g.gate)}: {_x(g.label)} [{_x(g.on_fail)}]</title>")
            o.append(_gate_icon(ix + 7, y, g.tone))
            o.append(f'<text x="{ix + 20:.1f}" y="{y + 4}" font-size="12" font-weight="600" class="t1">'
                     f'{_x(_fit(g.gate, iw - 20, 12))}</text>')
            o.append(f'<text x="{ix + 20:.1f}" y="{y + 20}" font-size="11" class="t2">'
                     f"{_x(_fit(f'{g.label} · {g.on_fail}', iw - 20, 11))}</text></g>")
            y += 38

    # 理由別の金額
    y = legend_top
    o.append(f'<text x="{pad}" y="{y}" font-size="13" font-weight="700" class="t1">理由別の金額</text>')
    o.append(_reason_bar(pad, y + 14, width - 2 * pad, 14, run.cost_by_reason, total))
    lx = pad
    for reason, cost in run.cost_by_reason.items():
        label = f"{REASON_LABELS[reason]} ({reason}) {_usd(cost)} · {cost / total if total else 0:.0%}"
        o.append(f'<rect x="{lx}" y="{y + 42}" width="10" height="10" rx="2" class="r-{reason}"/>'
                 f'<text x="{lx + 16}" y="{y + 51}" font-size="12" class="t1">{_x(label)}</text>')
        lx += 16 + _width(label) * 7.2 + 28
    notes = []
    if run.mismatches:
        c = run.mismatches[0]
        more = f" ほか {len(run.mismatches) - 1} 件" if len(run.mismatches) > 1 else ""
        notes.append(f"頼んだモデルと応えたモデルの食い違い: {c.stage} ({c.model_requested} → {c.model_served}){more}")
    if run.uncosted:
        notes.append(f"料金表に無いモデルの呼び出し {len(run.uncosted)} 件 (金額に入っていない)")
    for k, note in enumerate(notes):
        ny = y + 78 + 18 * k
        o.append(_gate_icon(pad + 7, ny - 4, "warning"))
        o.append(f'<text x="{pad + 20}" y="{ny}" font-size="12" class="t1">{_x(note)}</text>')
    o.append("</svg>")
    return "\n".join(o) + "\n"


# ---------------------------------------------------------------- HTML (表つきの 1 枚)

_HTML_STYLE = """
:root{--bg:#ffffff;--text:#191919;--muted:#666666;--rule:#e2e2e2;--head:#f7f7f7}
@media (prefers-color-scheme:dark){:root:not([data-theme="light"]){--bg:#191919;--text:#efefef;--muted:#9c9c9c;--rule:#383838;--head:#222222}}
:root[data-theme="dark"]{--bg:#191919;--text:#efefef;--muted:#9c9c9c;--rule:#383838;--head:#222222}
body{margin:0;background:var(--bg);color:var(--text);font:14px/1.6 "Hiragino Sans","Noto Sans JP","Yu Gothic UI",system-ui,sans-serif}
main{max-width:960px;margin:0 auto;padding:24px 16px 48px}
svg{max-width:100%;height:auto;display:block}
h2{font-size:15px;margin:32px 0 8px}
.scroll{overflow-x:auto}
table{border-collapse:collapse;width:100%;font-variant-numeric:tabular-nums}
th,td{padding:6px 10px;border-bottom:1px solid var(--rule);text-align:left;white-space:nowrap}
th{background:var(--head);font-weight:600;color:var(--muted)}
td.n{text-align:right}td.wrap{white-space:normal}
"""


def render_html(run: RunSummary) -> str:
    def table(header: list[str], rows: list[list[str]], numeric: set[int]) -> str:
        head = "".join(f"<th>{_x(h)}</th>" for h in header)
        body = "".join(
            "<tr>" + "".join(
                f'<td class="{"n" if i in numeric else "wrap" if i == len(r) - 1 else ""}">{_x(c)}</td>'
                for i, c in enumerate(r)
            ) + "</tr>"
            for r in rows
        )
        return f'<div class="scroll"><table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>'

    gates = [
        [g.stage, g.gate, g.on_fail, f"{GATE_MARK[g.tone]} {g.label}", " → ".join(g.verdicts),
         g.waive_reason or (_findings_text(g.first_findings) if "fail" in g.verdicts else "")]
        for s in run.stages for g in s.gates
    ]
    calls = [
        [c.stage, str(c.attempt), c.reason, c.model_requested,
         c.model_served + (" (食い違い)" if c.mismatch else ""), f"{c.usage.input:,}", f"{c.usage.output:,}",
         f"{c.usage.cache_read:,}", _usd(c.cost_usd), f"{c.latency_ms:,} ms"]
        for c in run.calls
    ]
    total = run.total_cost or 1.0
    reasons = [[r, REASON_LABELS[r], _usd(v), f"{v / total:.1%}"] for r, v in run.cost_by_reason.items()]
    return f"""<!doctype html>
<html lang="ja"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>実行のレポート</title><style>{_HTML_STYLE}</style></head>
<body><main>
{render_svg(run)}
<h2>ゲート</h2>
{table(["ステージ", "ゲート", "落ちた時", "結果", "試行ごとの判定", "指摘・免除の理由"], gates, set())}
<h2>呼び出し</h2>
{table(["ステージ", "試行", "理由", "頼んだモデル", "応えたモデル", "入力", "出力", "キャッシュ読", "金額", "時間"],
       calls, {1, 5, 6, 7, 8, 9})}
<h2>理由別の金額</h2>
{table(["理由", "", "金額", "割合"], reasons, {2, 3})}
</main></body></html>
"""
