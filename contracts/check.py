#!/usr/bin/env python3
"""contracts/check.py — validate a value against one of the engine's published schemas (stdlib only).

The engine ships no third-party runtime deps and the apps must be able to run their contract tests
on a clean clone, so this is a deliberately small JSON-Schema subset: type, required, properties,
additionalProperties, items, enum, minimum, pattern (re.fullmatch), nullable types as a type list.
Anything a schema here needs beyond that is a reason to extend THIS file, not to add a dependency.

Two behaviours to know: `enum` is checked before `type`, so a wrong-typed value that is also not in
the enum reports as "not in enum"; and `additionalProperties: false` with no `properties` refuses
every key (an object schema that allows nothing).

CLI: `python3 contracts/check.py` validates every fixture under contracts/fixtures/ against the
schema its name maps to (fixtures/<schema>.json or fixtures/<schema>-<variant>.json) and exits 1 on
the first violation, naming the path inside the value.
"""

from __future__ import annotations

import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
SCHEMA_DIR = os.path.join(HERE, "schemas")
FIXTURE_DIR = os.path.join(HERE, "fixtures")

_TYPES = {
    "object": dict,
    "array": list,
    "string": str,
    "integer": int,
    "number": (int, float),
    "boolean": bool,
    "null": type(None),
}


class ContractError(AssertionError):
    """A value does not meet a contract; str(e) names the schema, the path and the rule."""


def load_schema(name: str) -> dict:
    with open(os.path.join(SCHEMA_DIR, name + ".json"), encoding="utf-8") as fh:
        return json.load(fh)


def load_fixture(name: str):
    with open(os.path.join(FIXTURE_DIR, name + ".json"), encoding="utf-8") as fh:
        return json.load(fh)


def _is_type(value, t: str) -> bool:
    if t == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if t == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    return isinstance(value, _TYPES[t])


def validate(value, schema: dict, path: str = "$", name: str = "") -> None:
    """Raise ContractError at the first violation; return None when the value conforms."""

    def fail(rule: str) -> None:
        raise ContractError(f"{name or 'schema'}: {path}: {rule}")

    t = schema.get("type")
    if t is not None:
        types = t if isinstance(t, list) else [t]
        if not any(_is_type(value, x) for x in types):
            fail(f"expected type {'|'.join(types)}, got {type(value).__name__}")
    if "enum" in schema and value not in schema["enum"]:
        fail(f"{value!r} not in enum {schema['enum']}")
    if "minimum" in schema and isinstance(value, (int, float)) and not isinstance(value, bool):
        if value < schema["minimum"]:
            fail(f"{value!r} below minimum {schema['minimum']}")
    if (
        "pattern" in schema
        and isinstance(value, str)
        and not re.fullmatch(schema["pattern"], value)
    ):
        fail(f"{value!r} does not match /{schema['pattern']}/")
    if isinstance(value, dict):
        props = schema.get("properties", {})
        for key in schema.get("required", []):
            if key not in value:
                fail(f"missing required key {key!r}")
        for key, sub in props.items():
            if key in value:
                validate(value[key], sub, f"{path}.{key}", name)
        if schema.get("additionalProperties") is False:
            extra = sorted(set(value) - set(props))
            if extra:
                fail(f"unexpected keys {extra} (additionalProperties: false)")
    if isinstance(value, list) and "items" in schema:
        for i, item in enumerate(value):
            validate(item, schema["items"], f"{path}[{i}]", name)


def check(value, schema_name: str) -> None:
    """validate() against a named schema file. The one call every contract test makes.

    A schema describes ONE instance; a list handed to an object schema is validated element-wise,
    which is how a `cct top --json` array or a bus file's rows are checked in one call.
    """
    schema = load_schema(schema_name)
    if isinstance(value, list) and schema.get("type") == "object":
        for i, item in enumerate(value):
            validate(item, schema, f"$[{i}]", schema_name)
        return
    validate(value, schema, name=schema_name)


def main(argv: list[str]) -> int:
    schemas = sorted(f[:-5] for f in os.listdir(SCHEMA_DIR) if f.endswith(".json"))
    fixtures = sorted(f[:-5] for f in os.listdir(FIXTURE_DIR) if f.endswith(".json"))
    n = 0
    for fx in fixtures:
        schema = next(
            (
                s
                for s in sorted(schemas, key=len, reverse=True)
                if fx == s or fx.startswith(s + "-")
            ),
            None,
        )
        if schema is None:
            print(
                f"contracts: fixture {fx}.json has no schema (name it <schema>.json or <schema>-<variant>.json)"
            )
            return 1
        try:
            check(load_fixture(fx), schema)
        except ContractError as e:
            print(f"contracts: FAIL {fx}.json: {e}")
            return 1
        n += 1
    print(f"contracts: {n} fixtures conform to {len(schemas)} schemas")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
