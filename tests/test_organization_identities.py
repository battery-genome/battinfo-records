"""Each organisation record holds exactly the Wikidata item curate_organizations.py names for it.

The curation table is the reviewed list of Wikidata items, so a record cannot gain or keep an item the
table does not name, and the table cannot name an item for a record that does not exist.

    uv run --no-project --with pytest pytest tests/test_organization_identities.py
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ORG_DIR = ROOT / "records" / "organization"


def load_known() -> dict[str, dict]:
    spec = importlib.util.spec_from_file_location("curate_organizations", ROOT / "scripts" / "curate_organizations.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.KNOWN


def wikidata_iris(value: object) -> list[str]:
    values = [value] if isinstance(value, str) else list(value or [])
    return [v for v in values if "wikidata.org/" in v]


def test_records_hold_only_the_curated_wikidata_item() -> None:
    known = load_known()
    mismatches = {}
    for path in sorted(ORG_DIR.glob("*/record.json")):
        org = json.loads(path.read_text(encoding="utf-8"))["organization"]
        found = wikidata_iris(org.get("same_as")) + wikidata_iris(org.get("sameAs"))
        expected = wikidata_iris(known.get(path.parent.name, {}).get("same_as"))
        if found != expected:
            mismatches[path.parent.name] = {"record": found, "curation table": expected}
    assert not mismatches


def test_each_curated_wikidata_item_has_a_record() -> None:
    missing = [
        slug
        for slug, patch in load_known().items()
        if wikidata_iris(patch.get("same_as")) and not (ORG_DIR / slug / "record.json").is_file()
    ]
    assert not missing
