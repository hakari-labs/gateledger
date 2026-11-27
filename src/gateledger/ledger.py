"""受領記録の置き場。実行ごとに 1 つの JSONL へ追記するだけで、サーバーは要らない。

採点役の判定の再利用と校正も、この置き場の記録から引く。
- 判定の索引: 全部の実行の記録から、再利用の元になる判定 (再利用でない物) を (基準の版, 見せた物の指紋) で引く。
  JSONL からいつでも作り直せるので、別のファイルには書かない (同じ Ledger の中では、書いた判定をその場で足す)。
- 校正: `calibration/calibrations.jsonl` に追記する。同じ (基準の版, モデル) は最後の行が効く。
"""

from __future__ import annotations

import json
import secrets
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from . import __version__
from .calibration import Calibration, Label, Source, measure
from .prices import PriceTable
from .records import CallRecord, GateRecord, Record, RunEnd, RunStart, fingerprint, record_adapter

JudgmentKey = tuple[str, str]  # (基準の版, 見せた物の指紋)


def new_run_id() -> str:
    """時刻 (ミリ秒まで) + 乱数 4 桁。ファイル名に使えて、名前の順が時刻の順になる。"""
    t = datetime.now(UTC)
    return t.strftime("%Y%m%dT%H%M%S") + f"{t.microsecond // 1000:03d}Z-" + secrets.token_hex(2)


class RunWriter:
    """1 回の実行の記録を書く口。書いた順に 1 行ずつ追記する。"""

    def __init__(self, path: Path, run_id: str, on_write: Callable[[Record], None] | None = None) -> None:
        self.path = path
        self.run_id = run_id
        self.cost_usd = 0.0
        self._on_write = on_write

    def write(self, record: Record) -> None:
        with self.path.open("a", encoding="utf-8") as f:
            f.write(record.model_dump_json() + "\n")
        if isinstance(record, CallRecord) and record.cost_usd is not None:
            self.cost_usd += record.cost_usd
        if self._on_write is not None:
            self._on_write(record)

    def end(self, status: Literal["ok", "blocked", "error"], error: str | None = None) -> None:
        self.write(RunEnd(run_id=self.run_id, status=status, error=error))


class Ledger:
    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)
        self._judgments: dict[JudgmentKey, list[GateRecord]] | None = None  # 初めて引く時に作る

    def path(self, run_id: str) -> Path:
        return self.root / f"{run_id}.jsonl"

    def open_run(self, pipeline: str, prices: PriceTable) -> RunWriter:
        self.root.mkdir(parents=True, exist_ok=True)
        run_id = new_run_id()
        while self.path(run_id).exists():  # 同じミリ秒に 2 本始めた時だけ引き直す
            run_id = new_run_id()
        writer = RunWriter(self.path(run_id), run_id, on_write=self._remember)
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

    # ------------------------------------------------------------ 判定の再利用

    def judgments(self, rubric: str, *, judged_fp: str | None = None) -> list[GateRecord]:
        """再利用の元になる採点役の判定 (再利用でない物) を古い順に。judged_fp で 1 つの見せた物に絞る。"""
        if self._judgments is None:
            self._judgments = {}
            for run_id in self.runs():
                for r in self.read(run_id):
                    self._remember(r)
        if judged_fp is not None:
            return list(self._judgments.get((rubric, judged_fp), []))
        return [r for (rub, _), rs in self._judgments.items() if rub == rubric for r in rs]

    def _remember(self, record: Record) -> None:
        if self._judgments is None or not isinstance(record, GateRecord) or record.judge is None:
            return
        if record.judge.reused_from is None:
            self._judgments.setdefault((record.judge.rubric, record.judge.judged_fp), []).append(record)

    # ------------------------------------------------------------ 校正

    @property
    def calibrations_path(self) -> Path:
        return self.root / "calibration" / "calibrations.jsonl"

    def calibration(self, rubric: str, model: str) -> Calibration | None:
        """(基準の版, 応えたモデル) の一番新しい校正。無ければ None。"""
        if not self.calibrations_path.exists():
            return None
        found = None
        with self.calibrations_path.open(encoding="utf-8") as f:
            for line in f:
                if line.strip():
                    cal = Calibration.model_validate_json(line)
                    if (cal.rubric, cal.model) == (rubric, model):
                        found = cal
        return found

    def calibrate(self, rubric: str, model: str, labels: str | Path) -> Calibration:
        """ラベル (JSONL・1 行に judged_fp と human か label) を、台帳にある `model` の判定と突き合わせて校正する。

        判定は "pass" か "fail" (採点役の判定の正否ではなく、ラベルを付けた側の判定)。人のラベルは `human`、
        別のモデルの合議で作ったラベルは `label` と `"source": "model_panel"` で書く (source の既定は human)。
        出どころの混ざったファイルは止める (校正の結果に出どころを 1 つだけ残すため)。同じ judged_fp は後の行が効く。
        台帳に判定の無いラベルがあれば止める (黙って外すと、件数と κ が実際と違って見える)。
        """
        human: dict[str, Label] = {}
        sources: set[str] = set()
        with Path(labels).open(encoding="utf-8") as f:
            for i, line in enumerate(f, 1):
                if not line.strip():
                    continue
                row = json.loads(line)
                value = row.get("label", row.get("human"))
                if value not in ("pass", "fail"):
                    raise ValueError(f"{labels}:{i} の human (または label) は 'pass' か 'fail' です: {value!r}")
                origin = row.get("source", "human")
                if origin not in ("human", "model_panel"):
                    raise ValueError(f"{labels}:{i} の source は 'human' か 'model_panel' です: {origin!r}")
                sources.add(origin)
                human[row["judged_fp"]] = value
        if len(sources) > 1:
            raise ValueError(
                f"{labels} に人のラベルとモデルの合議のラベルが混ざっています。出どころごとに分けてください"
            )
        pairs: list[tuple[Label, Label]] = []
        missing: list[str] = []
        for fp, label in human.items():
            mine = [r for r in self.judgments(rubric, judged_fp=fp) if r.judge and r.judge.model_served == model]
            if not mine or mine[0].verdict not in ("pass", "fail"):
                missing.append(fp)
                continue
            verdict: Label = "pass" if mine[0].verdict == "pass" else "fail"
            pairs.append((verdict, label))
        if missing:
            raise LookupError(
                f"{len(missing)} 件のラベルに、台帳 {self.root} の判定がありません (基準 {rubric}・モデル {model})。"
                f"例: {missing[0]}。基準の版とモデルが、ラベルを付けた判定と同じか見てください"
            )
        source: Source = "model_panel" if sources == {"model_panel"} else "human"
        cal = measure(rubric, model, pairs, fingerprint(sorted(human.items())), source)
        self.calibrations_path.parent.mkdir(parents=True, exist_ok=True)
        with self.calibrations_path.open("a", encoding="utf-8") as f:
            f.write(cal.model_dump_json() + "\n")
        return cal
