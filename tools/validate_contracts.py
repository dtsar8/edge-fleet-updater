#!/usr/bin/env python3
"""Validate docs/contracts/examples/*.valid.json against the JSON Schemas
in docs/contracts/schemas/, and assert *.invalid.json examples are rejected.

Requires the `jsonschema` package (Debian/Ubuntu: python3-jsonschema,
or `pip install jsonschema`). Run via `make test-contracts`.
"""
import json
import sys
from pathlib import Path

from jsonschema import Draft202012Validator

ROOT = Path(__file__).resolve().parent.parent
SCHEMAS = ROOT / "docs" / "contracts" / "schemas"
EXAMPLES = ROOT / "docs" / "contracts" / "examples"

# example file prefix -> schema file
SCHEMA_FOR = {
    "update-command": "update-command.schema.json",
    "status": "status.schema.json",
    "result": "result.schema.json",
}


def load(p: Path):
    with p.open(encoding="utf-8") as f:
        return json.load(f)


def main() -> int:
    errors = 0
    validators = {}
    for prefix, fname in SCHEMA_FOR.items():
        schema = load(SCHEMAS / fname)
        Draft202012Validator.check_schema(schema)
        validators[prefix] = Draft202012Validator(schema)

    for path in sorted(EXAMPLES.glob("*.json")):
        # Match by longest known schema prefix so variant examples like
        # "status-idle.valid.json" or "status-offline.valid.json" still
        # resolve to the "status" schema, not just exact "status.*.json".
        prefix = next(
            (p for p in sorted(SCHEMA_FOR, key=len, reverse=True)
             if path.name == f"{p}.valid.json" or path.name == f"{p}.invalid.json"
             or path.name.startswith(f"{p}-")),
            None,
        )
        kind = "valid" if ".valid." in path.name else "invalid" if ".invalid." in path.name else None
        if prefix is None:
            print(f"SKIP {path.name}: no schema mapping for this filename")
            continue
        doc = load(path)
        errs = sorted(validators[prefix].iter_errors(doc), key=lambda e: e.path)
        if kind == "valid":
            if errs:
                errors += 1
                print(f"FAIL {path.name}: expected valid, got:")
                for e in errs:
                    print(f"  - {list(e.path)}: {e.message}")
            else:
                print(f"OK   {path.name}: valid as expected")
        elif kind == "invalid":
            if errs:
                print(f"OK   {path.name}: rejected as expected ({errs[0].message})")
            else:
                errors += 1
                print(f"FAIL {path.name}: expected invalid, but schema accepted it")
        else:
            print(f"SKIP {path.name}: unknown kind {kind!r} (want .valid. or .invalid.)")

    if errors:
        print(f"\n{errors} contract example(s) FAILED")
        return 1
    print("\nAll contract examples behave as expected.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
