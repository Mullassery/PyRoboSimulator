#!/usr/bin/env python3
"""Fail on any type error that was not there before.

``mypy src/`` is strict and has a backlog. ``mypy_baseline.json`` says how many
errors of each kind each file may have; more than that fails, and so does less,
until the baseline is lowered with ``--update``. So the backlog only shrinks.

    python scripts/mypy_ratchet.py            # what CI runs
    python scripts/mypy_ratchet.py --update   # after fixing some
"""

import json
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BASELINE = ROOT / "mypy_baseline.json"
ERROR = re.compile(r"^(?P<file>[^:]+):\d+: error: .*\[(?P<code>[a-z-]+)\]$")


def main() -> int:
    run = subprocess.run(
        [sys.executable, "-m", "mypy", "src/", "--no-error-summary", "--hide-error-context"],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    lines = run.stdout.splitlines()
    errors = [m for m in map(ERROR.match, lines) if m]
    unread = [x for x in lines if ": error:" in x and not ERROR.match(x)]
    if run.returncode not in (0, 1) or unread or (run.returncode == 1 and not errors):
        print(run.stdout + run.stderr, "\nmypy could not check the code", sep="")
        return 2

    found = Counter(f"{m['file']} [{m['code']}]" for m in errors)
    if "--update" in sys.argv[1:]:
        BASELINE.write_text(json.dumps(dict(sorted(found.items())), indent=1) + "\n")
        print(f"{BASELINE.name}: {sum(found.values())} errors")
        return 0

    allowed = Counter(json.loads(BASELINE.read_text()))
    worse, better = found - allowed, allowed - found
    for key in sorted(worse):
        print(f"{key}: {found[key]} errors, {allowed[key]} allowed")
        path, code = key[:-1].split(" [")
        print(*(x for x in lines if x.startswith(path + ":") and x.endswith(f"[{code}]")), sep="\n")
    if worse:
        print(f"\n{sum(worse.values())} new type errors")
        return 1
    if better:
        print(*sorted(better), sep="\n")
        print(f"\n{sum(better.values())} fewer type errors: run {Path(__file__).name} --update")
        return 1
    print(f"No new type errors ({sum(found.values())} in the backlog)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
