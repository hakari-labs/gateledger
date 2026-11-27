"""受領記録の置き場。実行ごとに 1 つの JSONL へ追記するだけで、サーバーは要らない。"""

from __future__ import annotations

import secrets
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from . import __version__
from .prices import PriceTable
from .records import CallRecord, Record, RunEnd, RunStart, record_adapter


def new_run_id() -> str:
    """時刻 (ミリ秒まで) + 乱数 4 桁。ファイル名に使えて、名前の順が時刻の順になる。"""
    t = datetime.now(UTC)
    return t.strftime("%Y%m%dT%H%M%S") + f"{t.microsecond // 1000:03d}Z-" + secrets.token_hex(2)


class RunWriter:
    """1 回の実行の記録を書く口。書いた順に 1 行ずつ追記する。"""

    def __init__(self, path: Path, run_id: str) -> None:
        self.path = path
        self.run_id = run_id
        self.cost_usd = 0.0

    def write(self, record: Record) -> None:
        with self.path.open("a", encoding="utf-8") as f:
            f.write(record.model_dump_json() + "\n")
        if isinstance(record, CallRecord) and record.cost_usd is not None:
            self.cost_usd += record.cost_usd

    def end(self, status: Literal["ok", "blocked", "error"], error: str | None = None) -> None:
        self.write(RunEnd(run_id=self.run_id, status=status, error=error))


class Ledger:
    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)

    def path(self, run_id: str) -> Path:
        return self.root / f"{run_id}.jsonl"

    def open_run(self, pipeline: str, prices: PriceTable) -> RunWriter:
        self.root.mkdir(parents=True, exist_ok=True)
        run_id = new_run_id()
        while self.path(run_id).exists():  # 同じミリ秒に 2 本始めた時だけ引き直す
            run_id = new_run_id()
        writer = RunWriter(self.path(run_id), run_id)
        writer.write(RunStart(run_id=run_id, pipeline=pipeline, prices=prices.as_of, version=__version__))
        return writer

    def runs(self) -> list[str]:
        """記録のある実行の id を古い順に。"""
        return sorted(p.stem for p in self.root.glob("*.jsonl"))

    def latest(self) -> str:
        runs = self.runs()
        if not runs:
            raise FileNotFoundError(f"{self.root} に実行の記録がありません")
        return runs[-1]

    def read(self, run_id: str) -> list[Record]:
        with self.path(run_id).open(encoding="utf-8") as f:
            return [record_adapter.validate_json(line) for line in f if line.strip()]
