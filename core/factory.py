"""Check the catalog schema and build the operator for it."""

import json
from pathlib import Path


def catalog_kind(catalog_path):
    data = json.loads(Path(catalog_path).read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("Catalog must be an object")
    if data.get("schema_version") == "paradnaya/v1":
        return "paradnaya"
    raise ValueError("Unsupported catalog schema")


def operator_state_filename(catalog_path):
    catalog_kind(catalog_path)
    return "paradnaya.sqlite"


def create_operator(catalog_path, state_path, llm=None):
    catalog_kind(catalog_path)
    from .paradnaya import Operator
    return Operator(catalog_path, state_path, llm=llm)
