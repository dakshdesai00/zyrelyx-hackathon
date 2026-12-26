"""Verify a downloaded audit export offline: uv run python scripts/verify_export.py export.json [saved_checkpoint.json]

Pass a checkpoint you saved earlier to detect a chain that was completely rewritten since.
"""
import json
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
from tracekernel.audit import verify_chain  # noqa: E402
from tracekernel.replay import verify_history  # noqa: E402


def main() -> int:
    data = json.loads(pathlib.Path(sys.argv[1]).read_text())
    points, key = data["checkpoints"], data["public_key"]
    if len(sys.argv) > 2:
        saved = json.loads(pathlib.Path(sys.argv[2]).read_text())
        points, key = [*points, saved["checkpoint"]], saved["public_key"]
    result = verify_chain(data["records"], points, key, data["tenant_id"])
    print(json.dumps(result, indent=2))
    if not result["valid"]:
        return 1
    history = verify_history(data["records"])
    bad = [h for h in history if not h["match"]]
    print(f"replayed {len(history)} decisions from genesis, {len(bad)} mismatches")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
