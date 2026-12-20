"""
Item documents for the temporary menu. Pure functions: no DB, no Redis.

- ``build_item_document``: validates and normalises an item payload, fills Petpooja defaults and
  embeds its category, taxes and add-on groups (copied from the ``Registry``).
- ``merge_patch``: PATCH semantics for an item document.
- ``normalize_*_changes`` / ``apply_*_changes``: edits to a shared category, tax or add-on group,
  applied to every item document that carries it.
- ``compose_menu_document``: one store's Petpooja-shaped menu document, fed to PetpoojaMapper.

Rules (docs/temp-menu-management.md §4.5): the id is the key; an item save only *chooses* existing
categories/taxes/groups (the stored copy always wins) or creates new ones without an id; the
Petpooja fields ``item_categoryid`` / ``item_tax`` are always kept in step with the embedded copies.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, Awaitable, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from app.menu.defaults import (
    ADDON_ITEM_DEFAULTS,
    ATTRIBUTES,
    CATEGORY_DEFAULTS,
    ITEM_DEFAULTS,
    ORDERTYPES,
    TAX_DEFAULTS,
    VARIATION_DEFAULTS,
)
from app.menu.errors import ErrorCollector, MenuConflict

Allocate = Callable[[], Awaitable[str]]
"""Returns a fresh id (as a string) for something embedded in an item document."""

EMBEDDED_KEYS = ("category", "taxes", "addongroups")
SERVER_OWNED_KEYS = ("itemid",)
# A patch that sends either key of a pair replaces the whole pair (so a new category in a
# patch isn't overridden by the old item_categoryid).
_SELECTOR_PAIRS = (("item_categoryid", "category"), ("item_tax", "taxes"), ("addon", "addongroups"))

_ITEM_FLAGS = (
    "active",
    "ignore_taxes",
    "ignore_discounts",
    "is_combo",
    "is_recommend",
    "item_favorite",
    "itemaddonbasedon",
)
_ITEM_TEXT = ("itemdescription", "item_image_url", "variation_groupname")
_ORDER_TYPE_IDS = {"1", "2", "3"}
_ATTRIBUTE_IDS = {"1", "2", "3"}
_GST_TYPES = {"goods", "services"}
_MAX_MONEY = Decimal("100000")
_MAX_NAME = 200

CATEGORY_FIELDS = (
    "categoryname",
    "categoryrank",
    "active",
    "category_image_url",
    "categorytimings",
    "parent_category_id",
    "group_category_id",
    "tags",
)
TAX_FIELDS = (
    "taxname",
    "tax",
    "taxtype",
    "tax_taxtype",
    "tax_ordertype",
    "tax_coreortotal",
    "rank",
    "active",
    "description",
    "consider_in_core_amount",
)
ADDON_GROUP_FIELDS = ("addongroup_name", "addongroup_rank", "active", "addongroupitems")


# --------------------------------------------------------------------------------------------
# Scalar parsing
# --------------------------------------------------------------------------------------------
class _Invalid(ValueError):
    pass


def norm_name(value: Any) -> str:
    """Case- and whitespace-insensitive key for comparing names."""
    return " ".join(str(value or "").split()).casefold()


def _decimal(value: Any) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise _Invalid("must be a number")
    try:
        d = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        raise _Invalid("must be a number") from None
    if not d.is_finite():
        raise _Invalid("must be a number")
    return d


def parse_money(value: Any) -> str:
    """Price-like value → Petpooja string with 2 decimals ("200.00")."""
    d = _decimal(value)
    if d < 0:
        raise _Invalid("must be 0 or more")
    if d > _MAX_MONEY:
        raise _Invalid(f"must be at most {_MAX_MONEY}")
    return str(d.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def parse_rate(value: Any) -> str:
    """Tax percentage → Petpooja string without trailing zeros ("2.5", "18")."""
    d = _decimal(value)
    if d < 0 or d > 100:
        raise _Invalid("must be between 0 and 100")
    return format(d.normalize(), "f")


def parse_flag(value: Any) -> str:
    """Petpooja flag: accepts "1"/"0", 1/0, true/false → "1" or "0"."""
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, int) and value in (0, 1):
        return str(value)
    if isinstance(value, str) and value.strip().lower() in ("1", "0", "true", "false"):
        return "1" if value.strip().lower() in ("1", "true") else "0"
    raise _Invalid('must be "1" or "0"')


def parse_bool(value: Any) -> bool:
    return parse_flag(value) == "1"


def parse_count(value: Any) -> str:
    """Non-negative whole number → string ("3")."""
    if isinstance(value, bool):
        raise _Invalid("must be a whole number")
    if isinstance(value, int):
        n = value
    elif isinstance(value, str) and value.strip().isdigit():
        n = int(value.strip())
    else:
        raise _Invalid("must be a whole number")
    if n < 0:
        raise _Invalid("must be 0 or more")
    return str(n)


def parse_id_list(value: Any) -> List[str]:
    """CSV string or list of ids → list of id strings (empty entries dropped, order kept)."""
    if value is None:
        return []
    if isinstance(value, str):
        parts = value.split(",")
    elif isinstance(value, (list, tuple)):
        parts = []
        for v in value:
            if isinstance(v, bool) or not isinstance(v, (str, int)):
                raise _Invalid("must be ids as a comma-separated string or a list")
            parts.append(str(v))
    elif isinstance(value, int) and not isinstance(value, bool):
        parts = [str(value)]
    else:
        raise _Invalid("must be ids as a comma-separated string or a list")
    return [p.strip() for p in parts if p.strip()]


def parse_text(value: Any) -> str:
    if value is None:
        return ""
    if not isinstance(value, (str, int, float)) or isinstance(value, bool):
        raise _Invalid("must be text")
    return str(value)


def _required_name(value: Any, max_len: int = _MAX_NAME) -> str:
    if not isinstance(value, str) or not value.strip():
        raise _Invalid("is required")
    value = value.strip()
    if len(value) > max_len:
        raise _Invalid(f"must be at most {max_len} characters")
    return value


def _rank_key(value: Any) -> int:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return 0


def _parse_into(target: Dict[str, Any], key: str, parser: Callable[[Any], Any], errors: ErrorCollector,
                loc: Sequence[Any] = ()) -> None:
    if key not in target:
        return
    try:
        target[key] = parser(target[key])
    except _Invalid as e:
        errors.add([*loc, key], str(e))


# --------------------------------------------------------------------------------------------
# Registry: the stored copy of every shared category / tax / add-on group
# --------------------------------------------------------------------------------------------
@dataclass
class Registry:
    categories: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    taxes: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    addongroups: Dict[str, Dict[str, Any]] = field(default_factory=dict)

    @classmethod
    def from_documents(cls, documents: Iterable[Dict[str, Any]]) -> "Registry":
        registry = cls()
        for doc in documents:
            registry.add_document(doc)
        return registry

    def add_document(self, doc: Dict[str, Any]) -> None:
        cat = doc.get("category")
        if isinstance(cat, dict) and str(cat.get("categoryid") or "").strip():
            self.categories.setdefault(str(cat["categoryid"]), cat)
        for tax in doc.get("taxes") or []:
            if isinstance(tax, dict) and str(tax.get("taxid") or "").strip():
                self.taxes.setdefault(str(tax["taxid"]), tax)
        for group in doc.get("addongroups") or []:
            if isinstance(group, dict) and str(group.get("addongroupid") or "").strip():
                self.addongroups.setdefault(str(group["addongroupid"]), group)

    def category_named(self, name: Any) -> Optional[Dict[str, Any]]:
        key = norm_name(name)
        return next((c for c in self.categories.values() if norm_name(c.get("categoryname")) == key), None)

    def tax_named(self, name: Any, rate: Any) -> Optional[Dict[str, Any]]:
        key = norm_name(name)
        for tax in self.taxes.values():
            if norm_name(tax.get("taxname")) != key:
                continue
            try:
                if _decimal(tax.get("tax")) == _decimal(rate):
                    return tax
            except _Invalid:
                continue
        return None


# --------------------------------------------------------------------------------------------
# Shared-object field normalisation (used by item create and by the bulk edit endpoints)
# --------------------------------------------------------------------------------------------
def normalize_category_fields(values: Dict[str, Any], errors: ErrorCollector, *, require_name: bool,
                              strict: bool) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for key, value in values.items():
        if key == "categoryid":
            continue
        if key not in CATEGORY_FIELDS:
            if strict:
                errors.add([key], "can't be changed here")
            continue
        out[key] = value
    if require_name and "categoryname" not in out:
        errors.add(["categoryname"], "is required")
    _parse_into(out, "categoryname", lambda v: _required_name(v, 100), errors)
    _parse_into(out, "categoryrank", parse_count, errors)
    _parse_into(out, "active", parse_flag, errors)
    for key in ("category_image_url", "categorytimings", "group_category_id"):
        _parse_into(out, key, parse_text, errors)
    _parse_into(out, "parent_category_id", lambda v: parse_text(v) or "0", errors)
    return out


def normalize_tax_fields(values: Dict[str, Any], errors: ErrorCollector, *, require_core: bool,
                         strict: bool) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for key, value in values.items():
        if key == "taxid":
            continue
        if key not in TAX_FIELDS:
            if strict:
                errors.add([key], "can't be changed here")
            continue
        out[key] = value
    if require_core:
        for key in ("taxname", "tax"):
            if key not in out:
                errors.add([key], "is required")
    _parse_into(out, "taxname", lambda v: _required_name(v, 100), errors)
    _parse_into(out, "tax", parse_rate, errors)
    _parse_into(out, "active", parse_flag, errors)
    _parse_into(out, "consider_in_core_amount", parse_flag, errors)
    _parse_into(out, "rank", parse_count, errors)
    for key in ("taxtype", "tax_taxtype", "tax_coreortotal", "description"):
        _parse_into(out, key, parse_text, errors)
    if "tax_ordertype" in out:
        try:
            out["tax_ordertype"] = _order_types(out["tax_ordertype"])
        except _Invalid as e:
            errors.add(["tax_ordertype"], str(e))
    return out


def _order_types(value: Any) -> str:
    ids = parse_id_list(value)
    if not ids:
        raise _Invalid("needs at least one of 1 (delivery), 2 (pick up), 3 (dine in)")
    unknown = [i for i in ids if i not in _ORDER_TYPE_IDS]
    if unknown:
        raise _Invalid(f"unknown order type {', '.join(unknown)}; use 1, 2 or 3")
    return ",".join(sorted(set(ids), key=int))


# --------------------------------------------------------------------------------------------
# Item documents
# --------------------------------------------------------------------------------------------
async def build_item_document(data: Any, registry: Registry, allocate: Allocate,
                              root: Sequence[Any] = ("data",)) -> Dict[str, Any]:
    """Validate ``data`` and return the full item document to store. Raises 422 / 409."""
    errors = ErrorCollector(root)
    if not isinstance(data, dict):
        errors.add([], "must be an object")
        errors.raise_if_any()

    doc: Dict[str, Any] = copy.deepcopy(ITEM_DEFAULTS)
    for key, value in data.items():
        if key in SERVER_OWNED_KEYS or key in EMBEDDED_KEYS:
            continue
        doc[key] = copy.deepcopy(value)

    _parse_into(doc, "itemname", _required_name, errors)
    for key in _ITEM_FLAGS:
        _parse_into(doc, key, parse_flag, errors)
    for key in _ITEM_TEXT:
        _parse_into(doc, key, parse_text, errors)
    _parse_into(doc, "item_packingcharges", parse_money, errors)
    _parse_into(doc, "itemrank", parse_count, errors)
    _parse_into(doc, "tax_inclusive", parse_bool, errors)
    _parse_into(doc, "item_ordertype", _order_types, errors)
    _parse_into(doc, "in_stock", lambda v: parse_text(v) or "2", errors)
    if str(doc.get("item_attributeid")) not in _ATTRIBUTE_IDS:
        errors.add(["item_attributeid"], "must be 1 (veg), 2 (non-veg) or 3 (egg)")
    else:
        doc["item_attributeid"] = str(doc["item_attributeid"])
    if doc.get("gst_type") not in _GST_TYPES:
        errors.add(["gst_type"], 'must be "goods" or "services"')
    for key in ("item_tags", "cuisine", "variation", "addon"):
        if doc.get(key) is None:
            doc[key] = []
        elif not isinstance(doc[key], list):
            errors.add([key], "must be a list")
    if not isinstance(doc.get("item_info"), dict):
        errors.add(["item_info"], "must be an object")

    variations = await _build_variations(doc, allocate, errors) if isinstance(doc["variation"], list) else []
    doc["variation"] = variations
    doc["itemallowvariation"] = "1" if variations else "0"
    if variations:
        if not any(v.get("active") == "1" for v in variations):
            errors.add(["variation"], "needs at least one active variation")
        doc["price"] = "0.00"  # Petpooja convention: the chosen variation carries the price.
    elif "price" not in data:
        errors.add(["price"], "is required")
    else:
        _parse_into(doc, "price", parse_money, errors)

    category = await _resolve_category(data, registry, allocate, errors)
    doc["category"] = category
    doc["item_categoryid"] = category["categoryid"] if category else ""

    taxes = await _resolve_taxes(data, registry, allocate, errors)
    doc["taxes"] = taxes
    doc["item_tax"] = ",".join(t["taxid"] for t in taxes)

    refs, groups = _resolve_addons(data, registry, errors)
    doc["addon"] = refs
    doc["addongroups"] = groups
    doc["itemallowaddon"] = "1" if refs else "0"

    errors.raise_if_any()
    return doc


async def _build_variations(doc: Dict[str, Any], allocate: Allocate, errors: ErrorCollector) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    seen: set = set()
    for i, raw in enumerate(doc["variation"]):
        loc = ["variation", i]
        if not isinstance(raw, dict):
            errors.add(loc, "must be an object")
            continue
        var = {**copy.deepcopy(VARIATION_DEFAULTS), **copy.deepcopy(raw)}
        if "variationrank" not in raw:
            var["variationrank"] = str(i + 1)
        if "price" not in raw:
            errors.add([*loc, "price"], "is required")
        _parse_into(var, "name", _required_name, errors, loc)
        _parse_into(var, "price", parse_money, errors, loc)
        _parse_into(var, "item_packingcharges", parse_money, errors, loc)
        _parse_into(var, "active", parse_flag, errors, loc)
        _parse_into(var, "variationallowaddon", parse_flag, errors, loc)
        _parse_into(var, "variationrank", parse_count, errors, loc)
        _parse_into(var, "groupname", parse_text, errors, loc)
        if not var.get("groupname"):
            var["groupname"] = doc.get("variation_groupname") or ""
        if not isinstance(var.get("addon"), list):
            errors.add([*loc, "addon"], "must be a list")
        vid = str(var.get("id") or "").strip()
        if not vid or vid in seen:  # Keep ids clients send back: order_items.variation_id stores them.
            vid = await allocate()
        seen.add(vid)
        var["id"] = vid
        if not str(var.get("variationid") or "").strip():
            var["variationid"] = vid
        out.append(var)
    return out


async def _resolve_category(data: Dict[str, Any], registry: Registry, allocate: Allocate,
                            errors: ErrorCollector) -> Optional[Dict[str, Any]]:
    selector = data.get("item_categoryid")
    given = data.get("category")
    if given is not None and not isinstance(given, dict):
        errors.add(["category"], "must be an object")
        return None

    if selector not in (None, ""):
        cid, loc = str(selector).strip(), ["item_categoryid"]
    elif given and str(given.get("categoryid") or "").strip():
        cid, loc = str(given["categoryid"]).strip(), ["category", "categoryid"]
    else:
        cid, loc = None, []
    if cid is not None:
        found = registry.categories.get(cid)
        if not found:
            errors.add(loc, f"category {cid} does not exist")
            return None
        return copy.deepcopy(found)

    if not given:
        errors.add(["item_categoryid"], "is required (or send a new category without categoryid)")
        return None
    cat_errors = ErrorCollector([*errors.root, "category"])
    fields = normalize_category_fields(given, cat_errors, require_name=True, strict=False)
    errors.errors.extend(cat_errors.errors)
    if cat_errors:
        return None
    existing = registry.category_named(fields["categoryname"])
    if existing:
        raise MenuConflict(
            f'A category named "{fields["categoryname"]}" already exists. Use its id instead.',
            category_id=existing["categoryid"],
        )
    category = {**copy.deepcopy(CATEGORY_DEFAULTS), **fields, "categoryid": await allocate()}
    registry.categories[category["categoryid"]] = category
    return copy.deepcopy(category)


async def _resolve_taxes(data: Dict[str, Any], registry: Registry, allocate: Allocate,
                         errors: ErrorCollector) -> List[Dict[str, Any]]:
    given = data.get("taxes") or []
    if not isinstance(given, list):
        errors.add(["taxes"], "must be a list")
        return []
    if data.get("item_tax") is not None:
        try:
            ids = parse_id_list(data["item_tax"])
        except _Invalid as e:
            errors.add(["item_tax"], str(e))
            ids = []
    else:
        ids = [str(t["taxid"]).strip() for t in given if isinstance(t, dict) and str(t.get("taxid") or "").strip()]

    result: List[Dict[str, Any]] = []
    seen: set = set()
    for tid in ids:
        if tid in seen:
            continue
        found = registry.taxes.get(tid)
        if not found:
            errors.add(["item_tax"], f"tax {tid} does not exist")
            continue
        seen.add(tid)
        result.append(copy.deepcopy(found))

    for i, raw in enumerate(given):
        if not isinstance(raw, dict):
            errors.add(["taxes", i], "must be an object")
            continue
        if str(raw.get("taxid") or "").strip():
            continue  # A copy of an existing tax: item_tax decides which ones apply.
        tax_errors = ErrorCollector([*errors.root, "taxes", i])
        fields = normalize_tax_fields(raw, tax_errors, require_core=True, strict=False)
        errors.errors.extend(tax_errors.errors)
        if tax_errors:
            continue
        tax = registry.tax_named(fields["taxname"], fields["tax"])
        if tax is None:
            tax = {**copy.deepcopy(TAX_DEFAULTS), **fields, "taxid": await allocate()}
            registry.taxes[tax["taxid"]] = tax
        if tax["taxid"] not in seen:
            seen.add(tax["taxid"])
            result.append(copy.deepcopy(tax))
    return result


def _resolve_addons(data: Dict[str, Any], registry: Registry,
                    errors: ErrorCollector) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    refs = data.get("addon") or []
    given_groups = data.get("addongroups") or []
    if not isinstance(given_groups, list):
        errors.add(["addongroups"], "must be a list")
        given_groups = []
    for i, group in enumerate(given_groups):
        if isinstance(group, dict) and not str(group.get("addongroupid") or "").strip():
            errors.add(["addongroups", i],
                       "creating add-on groups isn't supported yet; attach an existing group by addon_group_id")
    if not isinstance(refs, list):
        return [], []

    out_refs: List[Dict[str, Any]] = []
    groups: List[Dict[str, Any]] = []
    seen: set = set()
    for i, raw in enumerate(refs):
        loc = ["addon", i]
        if not isinstance(raw, dict):
            errors.add(loc, "must be an object")
            continue
        gid = str(raw.get("addon_group_id") or "").strip()
        if not gid:
            errors.add([*loc, "addon_group_id"], "is required")
            continue
        if gid in seen:
            errors.add([*loc, "addon_group_id"], f"add-on group {gid} is listed twice")
            continue
        group = registry.addongroups.get(gid)
        if not group:
            errors.add([*loc, "addon_group_id"], f"add-on group {gid} does not exist")
            continue
        ref = {**copy.deepcopy(raw), "addon_group_id": gid}
        ref.setdefault("addon_item_selection_min", "0")
        ref.setdefault("addon_item_selection_max", "1")
        _parse_into(ref, "addon_item_selection_min", parse_count, errors, loc)
        _parse_into(ref, "addon_item_selection_max", parse_count, errors, loc)
        try:
            if int(ref["addon_item_selection_min"]) > int(ref["addon_item_selection_max"]):
                errors.add(loc, "addon_item_selection_min can't be more than addon_item_selection_max")
        except (TypeError, ValueError):
            pass  # Already reported above.
        seen.add(gid)
        out_refs.append(ref)
        groups.append(copy.deepcopy(group))
    return out_refs, groups


def merge_patch(previous: Dict[str, Any], patch: Dict[str, Any]) -> Dict[str, Any]:
    """Top-level merge. Sending either key of a selector pair replaces the pair."""
    merged = copy.deepcopy(previous)
    for selector, embedded in _SELECTOR_PAIRS:
        if selector in patch or embedded in patch:
            merged.pop(selector, None)
            merged.pop(embedded, None)
    for key, value in patch.items():
        merged[key] = copy.deepcopy(value)
    return merged


def strip_for_comparison(doc: Dict[str, Any]) -> Dict[str, Any]:
    """The parts of a definition that must match for two stores to share it."""
    return {k: v for k, v in doc.items() if k not in ("active", "in_stock")}


# --------------------------------------------------------------------------------------------
# Bulk edits of shared objects
# --------------------------------------------------------------------------------------------
def normalize_category_changes(changes: Any, registry: Registry, category_id: str) -> Dict[str, Any]:
    errors = ErrorCollector(())
    if not isinstance(changes, dict) or not changes:
        errors.add([], "send at least one field to change")
        errors.raise_if_any()
    fields = normalize_category_fields(changes, errors, require_name=False, strict=True)
    errors.raise_if_any()
    if "categoryname" in fields:
        other = registry.category_named(fields["categoryname"])
        if other and str(other["categoryid"]) != category_id:
            raise MenuConflict(f'A category named "{fields["categoryname"]}" already exists.',
                               category_id=other["categoryid"])
    return fields


def apply_category_changes(doc: Dict[str, Any], category_id: str, changes: Dict[str, Any]) -> bool:
    cat = doc.get("category")
    if not isinstance(cat, dict) or str(cat.get("categoryid")) != category_id:
        return False
    doc["category"] = {**cat, **copy.deepcopy(changes)}
    return True


def normalize_tax_changes(changes: Any) -> Dict[str, Any]:
    errors = ErrorCollector(())
    if not isinstance(changes, dict) or not changes:
        errors.add([], "send at least one field to change")
        errors.raise_if_any()
    fields = normalize_tax_fields(changes, errors, require_core=False, strict=True)
    errors.raise_if_any()
    return fields


def apply_tax_changes(doc: Dict[str, Any], tax_id: str, changes: Dict[str, Any]) -> bool:
    changed = False
    taxes = doc.get("taxes") or []
    for i, tax in enumerate(taxes):
        if isinstance(tax, dict) and str(tax.get("taxid")) == tax_id:
            taxes[i] = {**tax, **copy.deepcopy(changes)}
            changed = True
    return changed


async def normalize_addon_group_changes(changes: Any, allocate: Allocate) -> Dict[str, Any]:
    errors = ErrorCollector(())
    if not isinstance(changes, dict) or not changes:
        errors.add([], "send at least one field to change")
        errors.raise_if_any()
    out: Dict[str, Any] = {}
    for key, value in changes.items():
        if key not in ADDON_GROUP_FIELDS:
            errors.add([key], "can't be changed here")
            continue
        out[key] = copy.deepcopy(value)
    _parse_into(out, "addongroup_name", lambda v: _required_name(v, 100), errors)
    _parse_into(out, "addongroup_rank", parse_count, errors)
    _parse_into(out, "active", parse_flag, errors)
    if "addongroupitems" in out:
        items = out["addongroupitems"]
        if not isinstance(items, list):
            errors.add(["addongroupitems"], "must be a list")
        else:
            seen: set = set()
            normalized = []
            for i, raw in enumerate(items):
                loc = ["addongroupitems", i]
                if not isinstance(raw, dict):
                    errors.add(loc, "must be an object")
                    continue
                item = {**copy.deepcopy(ADDON_ITEM_DEFAULTS), **copy.deepcopy(raw)}
                if "addonitem_rank" not in raw:
                    item["addonitem_rank"] = str(i + 1)
                if "addonitem_price" not in raw:
                    errors.add([*loc, "addonitem_price"], "is required")
                _parse_into(item, "addonitem_name", _required_name, errors, loc)
                _parse_into(item, "addonitem_price", parse_money, errors, loc)
                _parse_into(item, "addonitem_rank", parse_count, errors, loc)
                _parse_into(item, "active", parse_flag, errors, loc)
                if str(item.get("attributes")) not in _ATTRIBUTE_IDS:
                    errors.add([*loc, "attributes"], "must be 1 (veg), 2 (non-veg) or 3 (egg)")
                else:
                    item["attributes"] = str(item["attributes"])
                aid = str(item.get("addonitemid") or "").strip()
                if not aid or aid in seen:  # Keep ids: order_items.addon_items stores them.
                    aid = await allocate()
                seen.add(aid)
                item["addonitemid"] = aid
                normalized.append(item)
            out["addongroupitems"] = normalized
    errors.raise_if_any()
    return out


def apply_addon_group_changes(doc: Dict[str, Any], group_id: str, changes: Dict[str, Any]) -> bool:
    changed = False
    groups = doc.get("addongroups") or []
    for i, group in enumerate(groups):
        if isinstance(group, dict) and str(group.get("addongroupid")) == group_id:
            groups[i] = {**group, **copy.deepcopy(changes)}
            changed = True
    return changed


# --------------------------------------------------------------------------------------------
# Store menu document
# --------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class StoreInfo:
    id: int
    name: str
    code: str


@dataclass(frozen=True)
class ComposeRow:
    item_id: int
    availability: int
    definition_id: int
    data: Dict[str, Any]


def is_live(row: ComposeRow) -> bool:
    return str(row.data.get("active", "1")) == "1" and int(row.availability) == 1


def renumbered_item_ranks(definitions: Iterable[Tuple[int, Dict[str, Any]]]) -> Dict[int, str]:
    """
    New itemrank values, 1..n across all items, in the order the kiosk lists them now (itemrank, then
    definition id). Returns only the definitions whose itemrank changes.

    Petpooja menus often give every item the same itemrank, so the order then rests on definition ids,
    and a copy made for one store (a split, which gets a new id) would move to the end. Numbering
    removes those ties. Every store keeps its exact order (categories interleave in Petpooja's list),
    because every store sorts by this key.
    """
    ordered = sorted(definitions, key=lambda d: (_rank_key(d[1].get("itemrank")), d[0]))
    return {
        definition_id: str(position)
        for position, (definition_id, data) in enumerate(ordered, start=1)
        if str(data.get("itemrank")) != str(position)
    }


def sort_rows(rows: Iterable[ComposeRow]) -> List[ComposeRow]:
    """itemrank, then creation order (imports insert in Petpooja's order, so the kiosk order is kept)."""
    return sorted(rows, key=lambda r: (_rank_key(r.data.get("itemrank")), r.definition_id, int(r.item_id)))


def compose_menu_document(store: StoreInfo, rows: Iterable[ComposeRow],
                          include_unavailable: bool = False) -> Dict[str, Any]:
    """One store's menu in the exact shape Petpooja pushed (input to PetpoojaMapper)."""
    items: List[Dict[str, Any]] = []
    categories: Dict[str, Tuple[int, Dict[str, Any]]] = {}
    taxes: Dict[str, Dict[str, Any]] = {}
    groups: Dict[str, Dict[str, Any]] = {}

    for row in sort_rows(rows):
        live = is_live(row)
        if not live and not include_unavailable:
            continue
        doc = copy.deepcopy(row.data)
        category = doc.pop("category", None)
        item_taxes = doc.pop("taxes", None) or []
        item_groups = doc.pop("addongroups", None) or []
        if isinstance(category, dict) and str(category.get("categoryid") or "").strip():
            categories.setdefault(str(category["categoryid"]), (len(categories), category))
        for tax in item_taxes:
            if isinstance(tax, dict) and str(tax.get("taxid") or "").strip():
                taxes.setdefault(str(tax["taxid"]), tax)
        for group in item_groups:
            if isinstance(group, dict) and str(group.get("addongroupid") or "").strip():
                groups.setdefault(str(group["addongroupid"]), group)
        doc["itemid"] = str(row.item_id)
        doc["active"] = "1" if live else "0"
        items.append(doc)

    ordered_categories = [
        cat for _, cat in sorted(categories.values(), key=lambda pair: (_rank_key(pair[1].get("categoryrank")), pair[0]))
    ]
    return {
        "success": "1",
        "message": "Menu items are successfully listed.",
        "menu_source": "temp",
        "restaurants": [{
            "restaurantid": str(store.id),
            "active": "1",
            "details": {"restaurantname": store.name, "restname": store.name, "store_code": store.code},
        }],
        "ordertypes": copy.deepcopy(ORDERTYPES),
        "categories": ordered_categories,
        "parentcategories": [],
        "group_categories": [],
        "items": items,
        "variations": [],
        "addongroups": list(groups.values()),
        "attributes": copy.deepcopy(ATTRIBUTES),
        "discounts": [],
        "taxes": list(taxes.values()),
        "tables": [],
    }
