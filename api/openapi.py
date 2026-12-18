"""Writes the OpenAPI description that the contract test compares with (`make api-openapi`)."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from api.app import create_app

SNAPSHOT = Path(__file__).with_name("openapi.json")


def description() -> dict[str, Any]:
    schema: dict[str, Any] = create_app().openapi()
    return schema


def render(schema: dict[str, Any]) -> str:
    return json.dumps(schema, indent=2, sort_keys=True) + "\n"


def main() -> int:
    SNAPSHOT.write_text(render(description()))
    print(f"written to {SNAPSHOT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
