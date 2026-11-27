"""コマンドの入口。週 1 は `gateledger report` だけ。"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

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
    args = parser.parse_args(argv)

    ledger = Ledger(args.dir)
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


if __name__ == "__main__":
    raise SystemExit(main())
