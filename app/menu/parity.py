"""
Parity check: does a store's rebuilt menu give the kiosk the same catalog as the Petpooja JSON?

Both documents go through PetpoojaMapper (what the kiosk and order pricing actually read). Items are
compared in order. Categories, taxes and add-on groups are compared only where the original's live
items use them: the rebuilt menu only carries what its items use, by design.
"""

from typing import Any, Dict, List

from app.services.petpooja_mapper import PetpoojaMapper


def _diff_fields(a: Dict[str, Any], b: Dict[str, Any]) -> List[str]:
    return sorted(k for k in set(a) | set(b) if a.get(k) != b.get(k))


def _compare_by_id(label: str, original: Dict[str, Dict], rebuilt: Dict[str, Dict], out: List[str]) -> None:
    for oid, obj in original.items():
        other = rebuilt.get(oid)
        if other is None:
            out.append(f"{label} {oid} missing")
        elif (fields := _diff_fields(obj, other)):
            out.append(f"{label} {oid} differs in {', '.join(fields)}")


def catalog_differences(original_menu: Dict[str, Any], rebuilt_menu: Dict[str, Any], limit: int = 50) -> List[str]:
    a = PetpoojaMapper(original_menu).build()
    b = PetpoojaMapper(rebuilt_menu).build()
    out: List[str] = []

    a_items = {i["itemId"]: i for i in a["items"]}
    b_items = {i["itemId"]: i for i in b["items"]}
    for iid in a_items.keys() - b_items.keys():
        out.append(f"item {iid} ({a_items[iid].get('itemName')}) missing")
    for iid in b_items.keys() - a_items.keys():
        out.append(f"item {iid} ({b_items[iid].get('itemName')}) extra")
    for iid in a_items.keys() & b_items.keys():
        if (fields := _diff_fields(a_items[iid], b_items[iid])):
            out.append(f"item {iid} ({a_items[iid].get('itemName')}) differs in {', '.join(fields)}")
    common_a = [i["itemId"] for i in a["items"] if i["itemId"] in b_items]
    common_b = [i["itemId"] for i in b["items"] if i["itemId"] in a_items]
    if common_a != common_b:
        out.append("item order differs")

    used_categories = {i["categoryId"] for i in a["items"]}
    used_taxes = {t for i in a["items"] for t in i.get("taxTypeIds", [])}
    used_groups = {str(r.get("addon_group_id")) for i in a["items"] for r in i.get("addon") or [] if isinstance(r, dict)}

    _compare_by_id(
        "category",
        {c["categoryId"]: c for c in a["categories"] if c["categoryId"] in used_categories},
        {c["categoryId"]: c for c in b["categories"]},
        out,
    )
    _compare_by_id(
        "tax",
        {t["taxTypeId"]: t for t in a["taxTypes"] if t["taxTypeId"] in used_taxes},
        {t["taxTypeId"]: t for t in b["taxTypes"]},
        out,
    )
    _compare_by_id(
        "add-on group",
        {g["addongroupid"]: g for g in a["addongroups"] if g["addongroupid"] in used_groups},
        {g["addongroupid"]: g for g in b["addongroups"]},
        out,
    )
    if len(out) > limit:
        out = out[:limit] + [f"… and {len(out) - limit} more"]
    return out
