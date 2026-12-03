#!/usr/bin/env bash
set -euo pipefail

RANGE="${1:-main..HEAD}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
POLICY_FILE="${REPO_ROOT}/tests/test_wording.py"

if [[ ! -f "${POLICY_FILE}" ]]; then
    echo "check_commits: policy file not found: ${POLICY_FILE}" >&2
    exit 2
fi

LOG_OUTPUT="$(git log --format='%H%x1f%s%n%b%x1e' "${RANGE}")"

printf '%s' "${LOG_OUTPUT}" | python3 -c '
import importlib.util
import sys
import types

policy_path = sys.argv[1]

if importlib.util.find_spec("pytest") is None:
    dummy = types.ModuleType("pytest")
    mark = types.SimpleNamespace(parametrize=lambda *_a, **_kw: (lambda fn: fn))
    dummy.mark = mark  # type: ignore[attr-defined]
    sys.modules["pytest"] = dummy

spec = importlib.util.spec_from_file_location("_wording_policy", policy_path)
if spec is None or spec.loader is None:
    print(f"check_commits: failed to load {policy_path}", file=sys.stderr)
    sys.exit(2)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)

raw = sys.stdin.read()
records = [rec for rec in raw.split("\x1e") if rec.strip()]
violations: list[str] = []
for record in records:
    if "\x1f" not in record:
        continue
    sha, message = record.split("\x1f", 1)
    short_sha = sha.strip()[:12]
    violations.extend(
        mod.find_violations(message, source=f"commit:{short_sha}", commit_mode=True)
    )

if violations:
    print("Commit wording policy violations:", file=sys.stderr)
    for item in violations:
        print(f"  {item}", file=sys.stderr)
    sys.exit(1)

print(f"check_commits: {len(records)} commit(s) checked, OK")
' "${POLICY_FILE}"
