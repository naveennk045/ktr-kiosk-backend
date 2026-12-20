"""
merge_menu_history(): the menu each store is seeded from at startup (migration 0002_temp_menu_seed).
What the kiosk serves today must come through unchanged; older items are added unavailable.

Run: .venv/bin/python -m unittest discover -s tests -t .
"""

import copy
import dataclasses
import unittest

from app.menu.document import Registry
from app.menu.import_plan import merge_menu_history, plan_import
from app.menu.parity import catalog_differences
from app.services.petpooja_mapper import PetpoojaMapper
from tests.menu.helpers import BANDRA, Allocator, compose, load_menu, rows_for


def item_like(menu: dict, itemid: str, name: str, **changes) -> dict:
    item = copy.deepcopy(menu["items"][0])
    item.update(itemid=itemid, itemname=name, **changes)
    return item


def history():
    """Today's menu plus two older ones (newest first)."""
    current = load_menu()
    first = current["items"][0]
    newer = copy.deepcopy(current)
    newer["items"] = [
        {**copy.deepcopy(first), "price": "1.00"},  # also on today's menu: today's copy must win
        item_like(current, "1300000001", "Old Masala Dose", price="150.00"),
    ]
    older = copy.deepcopy(current)
    older["categories"].append({**copy.deepcopy(current["categories"][0]), "categoryid": "8000001",
                                "categoryname": "Breakfast Specials"})
    older["categories"][0]["categoryname"] = "Renamed Long Ago"
    older["taxes"].append({**copy.deepcopy(current["taxes"][0]), "taxid": "8100001", "taxname": "Cess", "tax": "1"})
    older["addongroups"] = [{"active": "1", "addongroupid": "8200001", "addongroup_name": "Chutneys",
                             "addongroup_rank": "1", "addongroupitems": []}]
    older["items"] = [
        item_like(current, "1300000001", "Old Masala Dose", price="120.00"),  # newer menu's copy wins
        item_like(current, "1300000002", "Rava Idli", item_categoryid="8000001", item_tax="459996,8100001",
                  itemallowaddon="1", addon=[{"addon_group_id": "8200001", "addon_item_selection_min": "0",
                                              "addon_item_selection_max": "1"}]),
    ]
    return current, [newer, older]


class MenuHistoryTest(unittest.IsolatedAsyncioTestCase):
    def test_todays_items_unchanged_older_items_added_unavailable(self):
        current, older = history()
        before = copy.deepcopy(current)
        merged, counts = merge_menu_history(current, older)

        self.assertEqual(current, before, "the input menu must not be modified")
        self.assertEqual(counts, {"current_items": 23, "added_from_history": 2})
        self.assertEqual(merged["items"][:23], current["items"])
        added = {i["itemid"]: i for i in merged["items"][23:]}
        self.assertEqual(list(added), ["1300000001", "1300000002"])
        self.assertEqual(added["1300000001"]["price"], "150.00")
        self.assertTrue(all(i["active"] == "0" for i in added.values()))

    def test_brings_what_older_items_need_but_keeps_todays_copies(self):
        current, older = history()
        merged, _ = merge_menu_history(current, older)

        categories = {c["categoryid"]: c for c in merged["categories"]}
        self.assertEqual(categories["8000001"]["categoryname"], "Breakfast Specials")
        self.assertEqual(categories[current["categories"][0]["categoryid"]]["categoryname"],
                         current["categories"][0]["categoryname"])
        self.assertEqual(len(merged["categories"]), len(current["categories"]) + 1)
        self.assertIn("8100001", {t["taxid"] for t in merged["taxes"]})
        self.assertEqual([g["addongroupid"] for g in merged["addongroups"]], ["8200001"])

    async def test_seed_keeps_the_kiosk_and_older_items_can_be_switched_on(self):
        current, older = history()
        merged, _ = merge_menu_history(current, older)
        plan = await plan_import(merged, BANDRA.id, Registry(), [], set(), True, Allocator())

        self.assertEqual(plan.report["warnings"], [])
        self.assertEqual([l.availability for l in plan.listings], [1] * 23 + [0, 0])
        rows = rows_for(plan)
        self.assertEqual(catalog_differences(current, compose(BANDRA, rows)), [])

        rows = [dataclasses.replace(r, availability=1) if r.item_id == 1300000002 else r for r in rows]
        catalog = PetpoojaMapper(compose(BANDRA, rows)).build()
        shown = next(i for i in catalog["items"] if i["itemId"] == "1300000002")
        self.assertEqual(shown["categoryId"], "8000001")
        self.assertIn("8000001", {c["categoryId"] for c in catalog["categories"]})
        self.assertEqual(sorted(shown["taxTypeIds"]), ["459996", "8100001"])
        self.assertEqual(len(catalog["items"]), 24)

    def test_ignores_rows_and_items_it_cannot_read(self):
        current = load_menu()
        junk = [None, "text", {"items": [None, {"itemname": "no id"}, {"itemid": " "}]}, {"categories": []}]
        merged, counts = merge_menu_history(current, junk)
        self.assertEqual(counts["added_from_history"], 0)
        self.assertEqual(merged["items"], current["items"])

    def test_no_older_menus(self):
        current = load_menu()
        merged, counts = merge_menu_history(current, [])
        self.assertEqual(merged, current)
        self.assertEqual(counts, {"current_items": 23, "added_from_history": 0})


if __name__ == "__main__":
    unittest.main()
