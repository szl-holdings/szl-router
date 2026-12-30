"""Smoke the installed provider-attempt reader with a local JSONL fixture."""
import json
import math
from importlib.metadata import distribution
from importlib.util import find_spec
from pathlib import Path
import subprocess
import sys
import tempfile


def main() -> None:
    dist = distribution("szl-router")
    module_file = "szl_router/attempt_trail.py"
    if module_file not in {str(entry) for entry in dist.files or ()}:
        raise RuntimeError(f"installed szl-router wheel does not list {module_file}")
    spec = find_spec("szl_router.attempt_trail")
    installed_file = Path(dist.locate_file(module_file)).resolve()
    if spec is None or not spec.origin or Path(spec.origin).resolve() != installed_file:
        raise RuntimeError("attempt reader does not resolve to the installed wheel")

    with tempfile.TemporaryDirectory() as directory:
        trail = Path(directory) / "attempts.jsonl"
        attempts = [(True, 0.2), (False, 0.01), (True, None), (True, 0.21), (False, None)]
        with trail.open("w", encoding="utf-8") as stream:
            for index, (ok, seconds) in enumerate(attempts):
                record = dict(provider="fixture", model="local", ok=ok, latency_s=seconds, ts=index)
                stream.write(json.dumps(record) + "\n")
            stream.write("broken JSON\n")
        result = subprocess.run(
            [sys.executable, "-I", "-m", "szl_router.attempt_trail", str(trail), "--latency-budget-s", "0.2"],
            cwd=directory, stdout=subprocess.PIPE, text=True, check=True, timeout=15,
        )
        report = json.loads(result.stdout)

    assert report["schema"] == "szl.router.scorecard/v1"
    assert report["trail"] == {"lines": 6, "kept": 5, "corrupt": 1}
    budget = report["latency_budget"]
    assert budget["seconds"] == 0.2
    card = budget["cards"]["fixture:local"]
    assert card["attempts"] == 5 and card["successes_within_budget"] == 1
    assert card["successes_without_valid_latency"] == 1
    assert card["confirmed_share"] == 0.2 and card["possible_share"] == 0.4
    assert math.isclose(card["confirmed_share_wilson95_lower"], 0.036223160969787456)
    print("Installed attempt reader passed the five-attempt latency-budget check.")


if __name__ == "__main__":
    main()
