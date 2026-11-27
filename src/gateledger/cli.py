"""コマンドの入口。`gateledger report` (1 回の実行) と `gateledger calibrate` (採点役とラベルの一致)。"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .calibration import MIN_KAPPA, MIN_LABELS, Calibration
from .judge import Rubric
from .ledger import Ledger
from .report import render_html, render_svg, render_text, summarize


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="gateledger", description="多段の LLM パイプラインの受領記録を読む")
    sub = parser.add_subparsers(dest="command", required=True)
    report = sub.add_parser("report", help="1 回の実行をステージごとに出す (トークン・金額・合否)")
    report.add_argument("run_id", nargs="?", help="実行の id。省くと一番新しい実行")
    report.add_argument("--dir", default="runs", help="記録の置き場 (既定: runs)")
    report.add_argument("--svg", type=Path, help="README に貼る画像の書き出し先")
    report.add_argument("--html", type=Path, help="表つきの頁の書き出し先")
    cal = sub.add_parser(
        "calibrate", help="採点役の判定とラベル (人か、モデルの合議) の一致 (一致率・κ・混同行列) を測って記録する"
    )
    cal.add_argument("rubric", type=Path, help="基準のファイル (版は中身から決まる)")
    cal.add_argument(
        "labels",
        type=Path,
        help="ラベルの JSONL (1 行に judged_fp と human = pass / fail。合議のラベルは label と source = model_panel)",
    )
    cal.add_argument("--model", required=True, help="校正する採点役 (応えたモデル)")
    cal.add_argument("--dir", default="runs", help="記録の置き場 (既定: runs)")
    args = parser.parse_args(argv)

    ledger = Ledger(args.dir)
    if args.command == "calibrate":
        result = ledger.calibrate(Rubric.load(args.rubric).id, args.model, args.labels)
        sys.stdout.write(render_calibration(result))
        print(f"記録: {ledger.calibrations_path}")
        return 0
    try:
        run = summarize(ledger.read(args.run_id or ledger.latest()))
    except FileNotFoundError as e:
        parser.error(f"{e} (記録の置き場は --dir で指定する)")
    sys.stdout.write(render_text(run))
    for path, render in ((args.svg, render_svg), (args.html, render_html)):
        if path is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(render(run), encoding="utf-8")
            print(f"書き出し: {path}")
    return 0


def render_calibration(c: Calibration) -> str:
    ci = f" [{c.kappa_ci[0]:.2f}, {c.kappa_ci[1]:.2f}]" if c.kappa_ci else ""
    kappa = "出せない" if c.kappa is None else f"{c.kappa:.2f}{ci}"
    m = c.confusion
    reason = c.block_reason()
    power = "あり" if reason is None else f"なし ({reason})"
    who = "人" if c.source == "human" else "モデルの合議 (silver・人は見ていない)"
    side = "人" if c.source == "human" else "合議"
    return (
        "\n".join(
            [
                f"校正  基準 {c.rubric}  採点役 {c.model}",
                f"ラベルの出どころ: {who}",
                f"件数 {c.n}  一致率 {c.agreement:.0%}  κ {kappa}",
                "",
                f"混同行列 (行 = {side}・列 = 採点役)",
                "          pass   fail",
                f"  pass  {m['pass']['pass']:5d}  {m['pass']['fail']:5d}",
                f"  fail  {m['fail']['pass']:5d}  {m['fail']['fail']:5d}",
                "",
                f"止める権限 (κ {MIN_KAPPA} 以上・{MIN_LABELS} 件以上): {power}",
            ]
        )
        + "\n"
    )


if __name__ == "__main__":
    raise SystemExit(main())
