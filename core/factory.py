"""Select an explicit domain pack without mixing its runtime with legacy demos."""

import json
from pathlib import Path


def catalog_kind(catalog_path):
    data = json.loads(Path(catalog_path).read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("Catalog must be an object")
    if data.get("schema_version") == "paradnaya/v1":
        return "paradnaya"
    if data.get("schema_version") == 1:
        return "legacy"
    raise ValueError("Unsupported catalog schema")


def operator_state_filename(catalog_path):
    return "paradnaya.sqlite" if catalog_kind(catalog_path) == "paradnaya" else "operator.sqlite"


def create_operator(catalog_path, state_path, llm=None):
    if catalog_kind(catalog_path) == "paradnaya":
        from .paradnaya import Operator
    else:
        from .engine import Operator
    return Operator(catalog_path, state_path, llm=llm)
