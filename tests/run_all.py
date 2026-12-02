"""Run every test that does not need a model or an API key.

    python tests/run_all.py

These are deterministic and take under a minute. The model-driven evaluation is separate:
`python eval/run_eval.py`.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SUITES = (
    "test_safety.py",
    "test_portability.py",
    "test_injection.py",
    "test_agent_loop.py",
    "test_eval_harness.py",
    "test_end_to_end.py",
)


def main() -> int:
    failures = []
    for suite in SUITES:
        print(f"\n=== {suite} " + "=" * (60 - len(suite)))
        p = subprocess.run([sys.executable, str(ROOT / "tests" / suite)], cwd=ROOT)
        if p.returncode != 0:
            failures.append(suite)

    print()
    if failures:
        print(f"FAILED: {', '.join(failures)}")
        return 1
    print(f"all {len(SUITES)} suites passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
