import copy
import itertools
import json
from pathlib import Path

from app.menu.document import ComposeRow, Registry, StoreInfo, compose_menu_document

FIXTURES = Path(__file__).parent / "fixtures"
BANDRA = StoreInfo(1, "KTR Bandra", "KTR-BANDRA")
VERSOVA = StoreInfo(2, "KTR Versova", "KTR-VERSOVA")


def load_menu(name: str = "petpooja_menu_bandra.json") -> dict:
    return json.loads((FIXTURES / name).read_text())


class Allocator:
    """Stands in for temp_menu_ref_seq."""

    def __init__(self, start: int = 7_000_000_000):
        self._ids = itertools.count(start)
        self.issued = []

    async def __call__(self) -> str:
        value = str(next(self._ids))
        self.issued.append(value)
        return value


def rows_for(plan, existing_docs=None):
    """ComposeRows for a plan's listings; new definitions get ids 1..n, existing ones keep theirs."""
    existing_docs = existing_docs or {}
    rows = []
    for listing in plan.listings:
        if listing.new_definition_index is not None:
            def_id = listing.new_definition_index + 1
            data = plan.new_definitions[listing.new_definition_index]
        else:
            def_id = listing.existing_definition_id
            data = existing_docs[def_id]
        rows.append(ComposeRow(listing.item_id, listing.availability, def_id, copy.deepcopy(data)))
    return rows


def compose(store, rows, include_unavailable=False):
    return compose_menu_document(store, rows, include_unavailable=include_unavailable)


def registry_from(plan) -> Registry:
    return Registry.from_documents(plan.new_definitions)
