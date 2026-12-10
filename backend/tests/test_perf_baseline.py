"""Fork: the performance baseline script keeps working (tiny run)."""

import json
import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "perf_baseline.py"


def test_baseline_script_runs_on_a_tiny_library(tmp_path):
    out = tmp_path / "result.json"
    done = subprocess.run(
        [sys.executable, str(SCRIPT), "--series", "6", "--chapters", "5", "--archives", "4",
         "--repeat", "1", "--json", str(out)],
        capture_output=True, text=True, timeout=120, cwd=tmp_path)
    assert done.returncode == 0, done.stderr
    result = json.loads(out.read_text())
    assert result["overview_states"] == {"needs_review": 2, "ready": 4}
    assert result["catalog overview: one series row"]["catalog_db_opens"] > 0
    assert result["download duplicate check: cold (4 files)"]["file_calls"]["open"] == 4
