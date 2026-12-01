"""コマンドの入口。`gateledger report` (1 回の実行)・`gateledger calibrate` (採点役とラベルの一致)・`gateledger watch` (劣化の見張り)。"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .calibration import MIN_KAPPA, MIN_LABELS, Calibration
from .judge import Rubric
from .ledger import Ledger
from .report import render_html, render_svg, render_text, summarize
from .watch import parse_duration, render_watch, select_runs, watch


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="gateledger", description="Read the receipts of a multi-stage LLM pipeline")
    sub = parser.add_subparsers(dest="command", required=True)
    report = sub.add_parser("report", help="Show one run by stage (tokens, cost, pass/fail)")
    report.add_argument("run_id", nargs="?", help="Run id. Defaults to the latest run")
    report.add_argument("--dir", default="runs", help="Ledger directory (default: runs)")
    report.add_argument("--svg", type=Path, help="Write the README image here")
    report.add_argument("--html", type=Path, help="Write the page with tables here")
    cal = sub.add_parser(
        "calibrate",
        help="Measure and record how a judge agrees with labels (human or model panel): agreement, κ, confusion matrix",
    )
    cal.add_argument("rubric", type=Path, help="Rubric file (its version comes from the content)")
    cal.add_argument(
        "labels",
        type=Path,
        help="Labels as JSONL (judged_fp and human = pass / fail per line; model-panel labels use label and source = model_panel)",
    )
    cal.add_argument("--model", required=True, help="Judge to calibrate (the served model)")
    cal.add_argument("--dir", default="runs", help="Ledger directory (default: runs)")
    w = sub.add_parser(
        "watch",
        help="Compare recent runs with a baseline period and flag degradation (exit 1 when suspected)",
    )
    w.add_argument("--dir", default="runs", help="Ledger directory (default: runs)")
    w.add_argument("--window", default="1d", help="Recent period to check, ending now (default: 1d; e.g. 30m, 12h)")
    w.add_argument("--baseline", default="14d", help="Baseline period just before the window (default: 14d)")
    w.add_argument("--pipeline", help="Pipeline name. Required when the ledger holds more than one")
    w.add_argument("--alpha", type=float, default=0.05, help="Family-wise error rate for the shifts (default: 0.05)")
    args = parser.parse_args(argv)

    ledger = Ledger(args.dir)
    if args.command == "watch":
        try:
            base, cur = select_runs(
                ledger,
                window=parse_duration(args.window),
                baseline=parse_duration(args.baseline),
                pipeline=args.pipeline,
            )
            found = watch(base, cur, alpha=args.alpha)
        except ValueError as e:
            parser.error(str(e))
        sys.stdout.write(render_watch(found))
        return 1 if found.suspect else 0
    if args.command == "calibrate":
        try:
            result = ledger.calibrate(Rubric.load(args.rubric).id, args.model, args.labels)
        except (OSError, ValueError) as e:  # 無いファイル・ラベルの不備は、トレースバックでなく 1 行で返す
            parser.error(str(e))
        sys.stdout.write(render_calibration(result))
        print(f"Recorded: {ledger.calibrations_path}")
        return 0
    try:
        run = summarize(ledger.read(args.run_id or ledger.latest()))
    except FileNotFoundError as e:
        parser.error(f"{e} (set the ledger directory with --dir)")
    sys.stdout.write(render_text(run))
    for path, render in ((args.svg, render_svg), (args.html, render_html)):
        if path is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(render(run), encoding="utf-8")
            print(f"Wrote: {path}")
    return 0


def render_calibration(c: Calibration) -> str:
    ci = f" [{c.kappa_ci[0]:.2f}, {c.kappa_ci[1]:.2f}]" if c.kappa_ci else ""
    kappa = "n/a" if c.kappa is None else f"{c.kappa:.2f}{ci}"
    m = c.confusion
    reason = c.block_reason()
    power = "yes" if reason is None else f"no ({reason})"
    who = "human" if c.source == "human" else "model panel (silver, not checked by people)"
    side = "human" if c.source == "human" else "panel"
    return (
        "\n".join(
            [
                f"Calibration  rubric {c.rubric}  judge {c.model}",
                f"Label source: {who}",
                f"n {c.n}  agreement {c.agreement:.0%}  κ {kappa}",
                "",
                f"Confusion matrix (rows = {side}, columns = judge)",
                "          pass   fail",
                f"  pass  {m['pass']['pass']:5d}  {m['pass']['fail']:5d}",
                f"  fail  {m['fail']['pass']:5d}  {m['fail']['fail']:5d}",
                "",
                f"May block (κ ≥ {MIN_KAPPA}, ≥ {MIN_LABELS} labels): {power}",
            ]
        )
        + "\n"
    )


if __name__ == "__main__":
    raise SystemExit(main())
