"""README の最小の例が、書いてあるまま動くか (最初の画面の約束を腐らせない)。"""

import json
import re
import subprocess
import sys
from pathlib import Path

README = Path(__file__).resolve().parent.parent / "README.md"


def test_readme_minimal_example_runs_and_records_a_repair(tmp_path):
    code = re.findall(r"```python\n(.*?)```", README.read_text(encoding="utf-8"), re.DOTALL)[0]
    (tmp_path / "example.py").write_text(code, encoding="utf-8")
    done = subprocess.run([sys.executable, "example.py"], cwd=tmp_path, capture_output=True, text=True, check=True)

    assert "{'cause': 'clogged fuel filter', 'quote': 'fuel filter clogged'}" in done.stdout
    (run,) = (tmp_path / "runs").glob("*.jsonl")
    records = [json.loads(line) for line in run.read_text(encoding="utf-8").splitlines()]
    assert [r["reason"] for r in records if r["type"] == "call"] == ["initial", "repair"]
    assert [r["verdict"] for r in records if r["type"] == "gate"] == ["fail", "pass"]
