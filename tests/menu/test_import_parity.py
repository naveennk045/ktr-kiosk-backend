"""
The main acceptance test: a Petpooja menu imported into the temporary menu and rebuilt per store
must give the kiosk exactly the same catalog (PetpoojaMapper output) as the original JSON.

Run: .venv/bin/python -m unittest discover -s tests -t .
"""

import copy
import unittest

from app.menu.document import Registry
from app.menu.import_plan import ExistingDefinition, plan_import
from app.menu.parity import catalog_differences
from tests.menu.helpers import BANDRA, VERSOVA, Allocator, compose, load_menu, registry_from, rows_for


def menu_with_addons_and_variations() -> dict:
    """The real Bandra export plus an add-on group (as in older menus) and a sized item."""
    menu = load_menu()
    menu["addongroups"] = [{
        "active": "1", "addongroupid": "1912356", "addongroup_name": "Extras", "addongroup_rank": "1",
        "addongroupitems": [
            {"active": "1", "sap_code": "", "attributes": "1", "addonitemid": "62917294",
             "addonitem_name": "Neer Chutney", "addonitem_rank": "1", "addonitem_price": "40"},
            {"active": "0", "sap_code": "", "attributes": "1", "addonitemid": "62917295",
             "addonitem_name": "Old Chutney", "addonitem_rank": "2", "addonitem_price": "30"},
        ],
    }]
    medu = next(i for i in menu["items"] if i["itemname"] == "Medu Vada")
    medu.update(itemallowaddon="1", addon=[
        {"addon_group_id": "1912356", "addon_item_selection_max": "1", "addon_item_selection_min": "1"}
    ])
    coffee = next(i for i in menu["items"] if i["itemname"] == "Hot Filter Coffee")
    coffee.update(itemallowvariation="1", price="0", variation_groupname="Size", variation=[
        {"id": "111", "variationid": "11", "name": "Regular", "groupname": "Size", "price": "90.00",
         "active": "1", "item_packingcharges": "10", "variationrank": "1", "addon": [], "variationallowaddon": "0"},
        {"id": "112", "variationid": "12", "name": "Large", "groupname": "Size", "price": "120.00",
         "active": "1", "item_packingcharges": "10", "variationrank": "2", "addon": [], "variationallowaddon": "0"},
        {"id": "113", "variationid": "13", "name": "Jumbo", "groupname": "Size", "price": "150.00",
         "active": "0", "item_packingcharges": "10", "variationrank": "3", "addon": [], "variationallowaddon": "0"},
    ])
    return menu


class ImportParityTest(unittest.IsolatedAsyncioTestCase):
    async def test_bandra_export_rebuilds_identically(self):
        menu = load_menu()
        plan = await plan_import(menu, BANDRA.id, Registry(), [], set(), True, Allocator())
        self.assertEqual(plan.report["items"]["created"], len(menu["items"]))
        self.assertEqual(plan.report["categories"]["kept"], len(menu["categories"]))
        self.assertEqual(plan.report["taxes"]["kept"], 2)
        self.assertEqual(plan.report["warnings"], [])
        self.assertEqual(catalog_differences(menu, compose(BANDRA, rows_for(plan))), [])

    async def test_petpooja_ids_are_kept(self):
        menu = load_menu()
        plan = await plan_import(menu, BANDRA.id, Registry(), [], set(), True, Allocator())
        self.assertEqual([l.item_id for l in plan.listings], [int(i["itemid"]) for i in menu["items"]])
        extras = next(d for d in plan.new_definitions if d["itemname"] == "Extra Chutney")
        # order_service.py hard-codes these category ids for takeaway and KDS/TMS rules.
        self.assertEqual(extras["item_categoryid"], "9593393")
        self.assertEqual(extras["category"]["categoryid"], "9593393")
        self.assertEqual(extras["item_tax"], "459996,459997")
        self.assertNotIn("itemid", extras)

    async def test_second_store_links_to_the_same_definitions(self):
        menu = load_menu()
        first = await plan_import(menu, BANDRA.id, Registry(), [], set(), True, Allocator())
        docs = {i + 1: d for i, d in enumerate(first.new_definitions)}
        existing = [ExistingDefinition(def_id, d, {BANDRA.id}) for def_id, d in docs.items()]
        second = await plan_import(menu, VERSOVA.id, registry_from(first), existing, set(), True, Allocator())
        self.assertEqual(second.report["items"]["linked_to_existing"], len(menu["items"]))
        self.assertEqual(second.new_definitions, [])
        self.assertEqual(second.report["categories"]["reused"], len(menu["categories"]))
        self.assertEqual(catalog_differences(menu, compose(VERSOVA, rows_for(second, docs))), [])

    async def test_no_merge_creates_separate_definitions(self):
        menu = load_menu()
        first = await plan_import(menu, BANDRA.id, Registry(), [], set(), True, Allocator())
        existing = [ExistingDefinition(i + 1, d, {BANDRA.id}) for i, d in enumerate(first.new_definitions)]
        second = await plan_import(menu, VERSOVA.id, registry_from(first), existing, set(), False, Allocator())
        self.assertEqual(second.report["items"]["created"], len(menu["items"]))

    async def test_a_different_price_is_not_merged(self):
        menu = load_menu()
        first = await plan_import(menu, BANDRA.id, Registry(), [], set(), True, Allocator())
        existing = [ExistingDefinition(i + 1, d, {BANDRA.id}) for i, d in enumerate(first.new_definitions)]
        versova = copy.deepcopy(menu)
        versova["items"][0]["price"] = "210.00"
        second = await plan_import(versova, VERSOVA.id, registry_from(first), existing, set(), True, Allocator())
        self.assertEqual(second.report["items"]["created"], 1)
        self.assertEqual(second.report["items"]["linked_to_existing"], len(menu["items"]) - 1)

    async def test_reimport_skips_existing_items(self):
        menu = load_menu()
        taken = {int(i["itemid"]) for i in menu["items"]}
        plan = await plan_import(menu, BANDRA.id, Registry(), [], taken, True, Allocator())
        self.assertEqual(plan.report["items"]["skipped_existing"], len(menu["items"]))
        self.assertEqual(plan.listings, [])

    async def test_addons_and_variations_rebuild_identically(self):
        menu = menu_with_addons_and_variations()
        plan = await plan_import(menu, BANDRA.id, Registry(), [], set(), True, Allocator())
        self.assertEqual(plan.report["addon_groups"]["kept"], 1)
        medu = next(d for d in plan.new_definitions if d["itemname"] == "Medu Vada")
        self.assertEqual(medu["addongroups"][0]["addongroupid"], "1912356")
        self.assertEqual(catalog_differences(menu, compose(BANDRA, rows_for(plan))), [])

    async def test_inactive_petpooja_item_becomes_unavailable(self):
        menu = load_menu()
        menu["items"][0]["active"] = "0"
        plan = await plan_import(menu, BANDRA.id, Registry(), [], set(), True, Allocator())
        self.assertEqual(plan.listings[0].availability, 0)
        self.assertEqual(plan.new_definitions[0]["active"], "1")
        self.assertEqual(catalog_differences(menu, compose(BANDRA, rows_for(plan))), [])

    async def test_category_with_another_id_merges_by_name(self):
        menu = load_menu()
        first = await plan_import(menu, BANDRA.id, Registry(), [], set(), True, Allocator())
        versova = copy.deepcopy(menu)
        for cat in versova["categories"]:
            if cat["categoryname"] == "Idli":
                cat["categoryid"] = "9600001"
        for item in versova["items"]:
            if item["item_categoryid"] == "9534536":
                item["item_categoryid"] = "9600001"
        second = await plan_import(versova, VERSOVA.id, registry_from(first), [], set(), True, Allocator())
        self.assertEqual(second.report["categories"]["merged_by_name"], 1)
        self.assertTrue(any("9600001 merged into existing category 9534536" in w for w in second.report["warnings"]))
        idli = next(d for d in second.new_definitions if d["itemname"] == "Benne Idli")
        self.assertEqual(idli["item_categoryid"], "9534536")

    async def test_item_with_unknown_category_is_skipped_with_a_warning(self):
        menu = load_menu()
        menu["items"][0]["item_categoryid"] = "404"
        plan = await plan_import(menu, BANDRA.id, Registry(), [], set(), True, Allocator())
        self.assertEqual(plan.report["items"]["skipped_invalid"], 1)
        self.assertIn("category '404' is not in the menu", plan.report["warnings"][0])

    async def test_parity_check_catches_a_price_change(self):
        menu = load_menu()
        plan = await plan_import(menu, BANDRA.id, Registry(), [], set(), True, Allocator())
        plan.new_definitions[0]["price"] = "999.00"
        diffs = catalog_differences(menu, compose(BANDRA, rows_for(plan)))
        self.assertEqual(diffs, [f"item {menu['items'][0]['itemid']} (Benne Pudina Masala Dose) differs in price"])


if __name__ == "__main__":
    unittest.main()
