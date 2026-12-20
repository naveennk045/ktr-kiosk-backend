"""
Plans importing a Petpooja menu JSON into the temporary menu. Pure: the service applies the plan.

For each item, in the menu's own order (so the kiosk order stays the same):
1. embed its category, taxes and add-on groups, keeping Petpooja ids. A category already known by id
   is reused; otherwise one with the same name is reused (merged_by_name), so a second store doesn't
   show two "Idli" tabs. Taxes merge the same way by name and rate; add-on groups by id only.
2. skip it when the store already has a row with this item id (the import is idempotent).
3. with merge_across_stores, link to an existing definition from another store when the documents
   are identical (except active / in_stock); otherwise create a definition.
4. list it in the store with item_id = Petpooja itemid and availability = Petpooja active.

merge_menu_history() builds the menu a store is seeded from: what its kiosk serves today, plus every
older item it has had (unavailable), so admins can switch those back on instead of re-creating them.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from app.menu.defaults import CATEGORY_DEFAULTS, ITEM_DEFAULTS, TAX_DEFAULTS
from app.menu.document import (
    EMBEDDED_KEYS,
    SERVER_OWNED_KEYS,
    Allocate,
    Registry,
    parse_id_list,
    strip_for_comparison,
    _Invalid,
)


@dataclass
class ExistingDefinition:
    id: int
    data: Dict[str, Any]
    store_ids: Set[int]


@dataclass
class PlannedListing:
    item_id: int
    availability: int
    new_definition_index: Optional[int] = None  # index into ImportPlan.new_definitions
    existing_definition_id: Optional[int] = None


@dataclass
class ImportPlan:
    new_definitions: List[Dict[str, Any]] = field(default_factory=list)
    listings: List[PlannedListing] = field(default_factory=list)
    report: Dict[str, Any] = field(default_factory=dict)


def _index(rows: Any, key: str) -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    for row in rows or []:
        if isinstance(row, dict) and str(row.get(key) or "").strip():
            out.setdefault(str(row[key]).strip(), row)
    return out


class _Embedder:
    """Resolves a menu's categories / taxes / add-on groups against the registry, counting once per source id."""

    def __init__(self, registry: Registry, report: Dict[str, Any], warnings: List[str]):
        self.registry = registry
        self.report = report
        self.warnings = warnings
        self._categories: Dict[str, Dict[str, Any]] = {}
        self._taxes: Dict[str, Dict[str, Any]] = {}
        self._groups: Dict[str, Dict[str, Any]] = {}

    def category(self, src: Dict[str, Any]) -> Dict[str, Any]:
        sid = str(src["categoryid"]).strip()
        if sid in self._categories:
            return self._categories[sid]
        counts = self.report["categories"]
        if sid in self.registry.categories:
            resolved = self.registry.categories[sid]
            counts["reused"] += 1
        elif (same := self.registry.category_named(src.get("categoryname"))) is not None:
            resolved = same
            counts["merged_by_name"] += 1
            self.warnings.append(
                f'Category "{src.get("categoryname")}" {sid} merged into existing category {same["categoryid"]}.'
            )
        else:
            resolved = {**copy.deepcopy(CATEGORY_DEFAULTS), **copy.deepcopy(src), "categoryid": sid}
            self.registry.categories[sid] = resolved
            counts["kept"] += 1
        self._categories[sid] = resolved
        return resolved

    def tax(self, src: Dict[str, Any]) -> Dict[str, Any]:
        sid = str(src["taxid"]).strip()
        if sid in self._taxes:
            return self._taxes[sid]
        counts = self.report["taxes"]
        if sid in self.registry.taxes:
            resolved = self.registry.taxes[sid]
            counts["reused"] += 1
        elif (same := self.registry.tax_named(src.get("taxname"), src.get("tax"))) is not None:
            resolved = same
            counts["merged"] += 1
            self.warnings.append(f'Tax "{src.get("taxname")}" {sid} merged into existing tax {same["taxid"]}.')
        else:
            resolved = {**copy.deepcopy(TAX_DEFAULTS), **copy.deepcopy(src), "taxid": sid}
            self.registry.taxes[sid] = resolved
            counts["kept"] += 1
        self._taxes[sid] = resolved
        return resolved

    def group(self, src: Dict[str, Any]) -> Dict[str, Any]:
        sid = str(src["addongroupid"]).strip()
        if sid in self._groups:
            return self._groups[sid]
        counts = self.report["addon_groups"]
        if sid in self.registry.addongroups:
            resolved = self.registry.addongroups[sid]
            counts["reused"] += 1
        else:
            resolved = {**copy.deepcopy(src), "addongroupid": sid}
            self.registry.addongroups[sid] = resolved
            counts["kept"] += 1
        self._groups[sid] = resolved
        return resolved


async def plan_import(
    menu: Dict[str, Any],
    store_id: int,
    registry: Registry,
    existing_definitions: Iterable[ExistingDefinition],
    existing_item_ids: Set[int],
    merge_across_stores: bool,
    allocate: Allocate,
) -> ImportPlan:
    warnings: List[str] = []
    report: Dict[str, Any] = {
        "items": {"created": 0, "linked_to_existing": 0, "skipped_existing": 0, "skipped_invalid": 0},
        "categories": {"reused": 0, "merged_by_name": 0, "kept": 0},
        "taxes": {"reused": 0, "merged": 0, "kept": 0},
        "addon_groups": {"reused": 0, "kept": 0},
        "warnings": warnings,
    }
    plan = ImportPlan(report=report)
    embed = _Embedder(registry, report, warnings)

    categories = _index(menu.get("categories"), "categoryid")
    taxes = _index(menu.get("taxes"), "taxid")
    groups = _index(menu.get("addongroups"), "addongroupid")
    candidates = [d for d in existing_definitions if store_id not in d.store_ids] if merge_across_stores else []
    used_candidates: Set[int] = set()
    planned_ids: Set[int] = set()

    for position, raw in enumerate(menu.get("items") or []):
        if not isinstance(raw, dict):
            report["items"]["skipped_invalid"] += 1
            warnings.append(f"items[{position}] is not an object; skipped.")
            continue
        name = raw.get("itemname") or f"items[{position}]"
        itemid = str(raw.get("itemid") or "").strip()
        if not itemid.isdigit():
            report["items"]["skipped_invalid"] += 1
            warnings.append(f'"{name}": itemid {itemid!r} is not a number; skipped.')
            continue
        item_id = int(itemid)
        if item_id in existing_item_ids or item_id in planned_ids:
            report["items"]["skipped_existing"] += 1
            continue

        cat_src = categories.get(str(raw.get("item_categoryid") or "").strip())
        if cat_src is None:
            report["items"]["skipped_invalid"] += 1
            warnings.append(f'"{name}": category {raw.get("item_categoryid")!r} is not in the menu; skipped.')
            continue
        category = embed.category(cat_src)

        item_taxes: List[Dict[str, Any]] = []
        try:
            tax_ids = parse_id_list(raw.get("item_tax"))
        except _Invalid:
            tax_ids = []
            warnings.append(f'"{name}": item_tax {raw.get("item_tax")!r} is unreadable; imported without taxes.')
        for tid in tax_ids:
            src = taxes.get(tid)
            if src is None:
                warnings.append(f'"{name}": tax {tid} is not in the menu; left out.')
                continue
            tax = embed.tax(src)
            if all(t["taxid"] != tax["taxid"] for t in item_taxes):
                item_taxes.append(tax)

        refs: List[Dict[str, Any]] = []
        item_groups: List[Dict[str, Any]] = []
        for ref in raw.get("addon") or []:
            gid = str((ref or {}).get("addon_group_id") or "").strip() if isinstance(ref, dict) else ""
            src = groups.get(gid)
            if src is None:
                warnings.append(f'"{name}": add-on group {gid or "?"} is not in the menu; left out.')
                continue
            group = embed.group(src)
            if any(g["addongroupid"] == group["addongroupid"] for g in item_groups):
                continue
            refs.append({**copy.deepcopy(ref), "addon_group_id": group["addongroupid"]})
            item_groups.append(group)

        variations = copy.deepcopy(raw.get("variation") or [])
        for var in variations:
            if isinstance(var, dict) and not str(var.get("id") or "").strip():
                var["id"] = await allocate()
                var.setdefault("variationid", var["id"])
                warnings.append(f'"{name}": variation "{var.get("name")}" had no id; assigned {var["id"]}.')

        doc = {**copy.deepcopy(ITEM_DEFAULTS)}
        doc.update({k: copy.deepcopy(v) for k, v in raw.items() if k not in SERVER_OWNED_KEYS and k not in EMBEDDED_KEYS})
        doc.update(
            active="1",  # Store-level on/off lives in temp_items.availability.
            item_categoryid=category["categoryid"],
            category=copy.deepcopy(category),
            item_tax=",".join(t["taxid"] for t in item_taxes),
            taxes=copy.deepcopy(item_taxes),
            addon=refs,
            addongroups=copy.deepcopy(item_groups),
            variation=variations,
        )
        availability = 1 if str(raw.get("active")) == "1" else 0
        planned_ids.add(item_id)

        match = None
        if candidates:
            wanted = strip_for_comparison(doc)
            match = next(
                (d for d in candidates if d.id not in used_candidates and strip_for_comparison(d.data) == wanted),
                None,
            )
        if match is not None:
            used_candidates.add(match.id)
            plan.listings.append(PlannedListing(item_id, availability, existing_definition_id=match.id))
            report["items"]["linked_to_existing"] += 1
        else:
            plan.new_definitions.append(doc)
            plan.listings.append(PlannedListing(item_id, availability, new_definition_index=len(plan.new_definitions) - 1))
            report["items"]["created"] += 1

    return plan


def merge_menu_history(current: Dict[str, Any], older: Sequence[Dict[str, Any]]) -> Tuple[Dict[str, Any], Dict[str, int]]:
    """
    One menu holding every item a store has had, for seeding it.

    ``current`` is the menu the kiosk serves today: its items keep their data and ``active`` flag, so
    the store's kiosk is unchanged by the seed. ``older`` are earlier menus, newest first. An item found
    only there is added from the newest menu that has it, with ``active = "0"`` (seeded unavailable);
    its category, taxes and add-on groups come from that same menu when ``current`` lacks them.
    """
    merged = copy.deepcopy(current)
    items = merged.setdefault("items", [])
    lists = {key: merged.setdefault(key, []) for key in ("categories", "taxes", "addongroups")}
    known = {
        "categories": set(_index(lists["categories"], "categoryid")),
        "taxes": set(_index(lists["taxes"], "taxid")),
        "addongroups": set(_index(lists["addongroups"], "addongroupid")),
    }
    seen = {str(i.get("itemid") or "").strip() for i in items if isinstance(i, dict)}
    current_count = len(seen)
    added = 0

    def bring(key: str, wanted: str, source: Dict[str, Dict[str, Any]]) -> None:
        if wanted and wanted not in known[key] and wanted in source:
            lists[key].append(copy.deepcopy(source[wanted]))
            known[key].add(wanted)

    for menu in older:
        if not isinstance(menu, dict):
            continue
        categories = _index(menu.get("categories"), "categoryid")
        taxes = _index(menu.get("taxes"), "taxid")
        groups = _index(menu.get("addongroups"), "addongroupid")
        for raw in menu.get("items") or []:
            if not isinstance(raw, dict):
                continue
            itemid = str(raw.get("itemid") or "").strip()
            if not itemid or itemid in seen:
                continue
            seen.add(itemid)
            item = copy.deepcopy(raw)
            item["active"] = "0"
            items.append(item)
            added += 1
            bring("categories", str(item.get("item_categoryid") or "").strip(), categories)
            try:
                tax_ids = parse_id_list(item.get("item_tax"))
            except _Invalid:
                tax_ids = []
            for tid in tax_ids:
                bring("taxes", tid, taxes)
            for ref in item.get("addon") or []:
                if isinstance(ref, dict):
                    bring("addongroups", str(ref.get("addon_group_id") or "").strip(), groups)

    return merged, {"current_items": current_count, "added_from_history": added}
