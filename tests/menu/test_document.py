"""Item document rules: validation, defaults, embedding, PATCH merging, shared edits, composing."""

import copy
import unittest

from app.menu.defaults import ITEM_DEFAULTS
from app.menu.document import (
    ComposeRow,
    Registry,
    apply_addon_group_changes,
    apply_category_changes,
    apply_tax_changes,
    build_item_document,
    merge_patch,
    normalize_addon_group_changes,
    normalize_category_changes,
    normalize_tax_changes,
)
from app.menu.errors import MenuConflict, MenuValidationError
from app.menu.import_plan import plan_import
from app.services.petpooja_mapper import PetpoojaMapper
from tests.menu.helpers import BANDRA, Allocator, compose, load_menu

EXTRAS_GROUP = {
    "active": "1", "addongroupid": "1912356", "addongroup_name": "Extras", "addongroup_rank": "1",
    "addongroupitems": [{"active": "1", "attributes": "1", "addonitemid": "62917294",
                         "addonitem_name": "Neer Chutney", "addonitem_rank": "1", "addonitem_price": "40"}],
}


def new_item(**overrides):
    item = {"itemname": "Ghee Podi Thatte Idli", "price": "160", "item_categoryid": "9534536",
            "item_tax": "459996,459997"}
    item.update(overrides)
    return item


class DocumentTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        plan = await plan_import(load_menu(), BANDRA.id, Registry(), [], set(), True, Allocator())
        self.registry = Registry.from_documents(plan.new_definitions)
        self.registry.addongroups["1912356"] = copy.deepcopy(EXTRAS_GROUP)
        self.allocate = Allocator()

    async def build(self, data):
        return await build_item_document(data, self.registry, self.allocate)

    async def errors_for(self, data):
        with self.assertRaises(MenuValidationError) as ctx:
            await self.build(data)
        return {tuple(e["loc"]): e["msg"] for e in ctx.exception.errors}


class BuildItemDocumentTest(DocumentTestCase):
    async def test_minimal_item_gets_full_petpooja_shape(self):
        doc = await self.build(new_item())
        self.assertTrue(set(ITEM_DEFAULTS) <= set(doc))
        self.assertEqual(doc["price"], "160.00")
        self.assertEqual(doc["item_categoryid"], "9534536")
        self.assertEqual(doc["category"]["categoryname"], "Idli")
        self.assertEqual([t["taxid"] for t in doc["taxes"]], ["459996", "459997"])
        self.assertEqual(doc["item_tax"], "459996,459997")
        self.assertEqual((doc["itemallowvariation"], doc["itemallowaddon"]), ("0", "0"))

    async def test_server_owned_itemid_is_dropped_and_unknown_keys_kept(self):
        doc = await self.build(new_item(itemid="123", my_note="keep me"))
        self.assertNotIn("itemid", doc)
        self.assertEqual(doc["my_note"], "keep me")

    async def test_all_problems_are_reported_together(self):
        errors = await self.errors_for({"itemname": " ", "price": "-5", "item_categoryid": "1", "item_tax": "2"})
        self.assertEqual(errors[("data", "itemname")], "is required")
        self.assertEqual(errors[("data", "price")], "must be 0 or more")
        self.assertEqual(errors[("data", "item_categoryid")], "category 1 does not exist")
        self.assertEqual(errors[("data", "item_tax")], "tax 2 does not exist")

    async def test_price_is_required_without_variations(self):
        errors = await self.errors_for({"itemname": "X", "item_categoryid": "9534536"})
        self.assertEqual(errors[("data", "price")], "is required")

    async def test_flags_and_order_types_are_normalised(self):
        doc = await self.build(new_item(active=True, ignore_discounts=0, item_ordertype=[3, "1"], tax_inclusive="0"))
        self.assertEqual((doc["active"], doc["ignore_discounts"]), ("1", "0"))
        self.assertEqual(doc["item_ordertype"], "1,3")
        self.assertIs(doc["tax_inclusive"], False)
        errors = await self.errors_for(new_item(active="yes", item_ordertype="4", item_attributeid="9"))
        self.assertIn(("data", "active"), errors)
        self.assertIn(("data", "item_ordertype"), errors)
        self.assertIn(("data", "item_attributeid"), errors)

    async def test_stored_category_copy_always_wins(self):
        doc = await self.build(new_item(category={"categoryid": "9534536", "categoryname": "Renamed"}))
        self.assertEqual(doc["category"]["categoryname"], "Idli")

    async def test_new_category_gets_an_id(self):
        data = new_item(category={"categoryname": "Desserts", "categoryrank": 6})
        del data["item_categoryid"]
        doc = await self.build(data)
        self.assertEqual(doc["item_categoryid"], self.allocate.issued[0])
        self.assertEqual(doc["category"]["categoryname"], "Desserts")
        self.assertEqual(doc["category"]["categoryrank"], "6")

    async def test_new_category_with_an_existing_name_is_a_conflict(self):
        data = new_item(category={"categoryname": "  idli "})
        del data["item_categoryid"]
        with self.assertRaises(MenuConflict) as ctx:
            await self.build(data)
        self.assertEqual(ctx.exception.detail["category_id"], "9534536")

    async def test_new_tax_reuses_a_matching_one_or_gets_an_id(self):
        data = new_item(item_tax="459996", taxes=[{"taxname": "sgst", "tax": "2.50"}, {"taxname": "Cess", "tax": 1}])
        doc = await self.build(data)
        self.assertEqual([t["taxid"] for t in doc["taxes"]], ["459996", "459997", self.allocate.issued[0]])
        self.assertEqual(doc["taxes"][2]["tax"], "1")
        self.assertEqual(doc["item_tax"], f"459996,459997,{self.allocate.issued[0]}")

    async def test_variations_carry_the_price(self):
        doc = await self.build(new_item(variation_groupname="Size", variation=[
            {"name": "Regular", "price": 90},
            {"id": "555", "name": "Large", "price": "120", "active": "0"},
        ]))
        self.assertEqual((doc["itemallowvariation"], doc["price"]), ("1", "0.00"))
        self.assertEqual(doc["variation"][0]["id"], self.allocate.issued[0])
        self.assertEqual(doc["variation"][0]["groupname"], "Size")
        self.assertEqual(doc["variation"][1]["id"], "555")
        self.assertEqual([v["variationrank"] for v in doc["variation"]], ["1", "2"])

    async def test_variations_need_one_active(self):
        errors = await self.errors_for(new_item(variation=[{"name": "Regular", "price": 90, "active": "0"}]))
        self.assertEqual(errors[("data", "variation")], "needs at least one active variation")

    async def test_addons_attach_existing_groups_only(self):
        doc = await self.build(new_item(addon=[{"addon_group_id": "1912356", "addon_item_selection_max": 2}]))
        self.assertEqual(doc["itemallowaddon"], "1")
        self.assertEqual(doc["addongroups"][0]["addongroup_name"], "Extras")
        self.assertEqual(doc["addon"][0]["addon_item_selection_max"], "2")
        errors = await self.errors_for(new_item(
            addon=[{"addon_group_id": "1", "addon_item_selection_min": 3, "addon_item_selection_max": 1},
                   {"addon_group_id": "1912356", "addon_item_selection_min": 3, "addon_item_selection_max": 1}],
            addongroups=[{"addongroup_name": "New"}],
        ))
        self.assertEqual(errors[("data", "addon", 0, "addon_group_id")], "add-on group 1 does not exist")
        self.assertIn(("data", "addon", 1), errors)
        self.assertIn("isn't supported yet", errors[("data", "addongroups", 0)])


class MergePatchTest(DocumentTestCase):
    async def test_price_patch_keeps_category_and_taxes(self):
        doc = await self.build(new_item())
        patched = await self.build(merge_patch(doc, {"price": "170"}))
        self.assertEqual(patched["price"], "170.00")
        self.assertEqual(patched["category"], doc["category"])
        self.assertEqual(patched["taxes"], doc["taxes"])

    async def test_new_category_in_a_patch_replaces_the_old_selection(self):
        doc = await self.build(new_item())
        patched = await self.build(merge_patch(doc, {"category": {"categoryname": "Desserts"}}))
        self.assertEqual(patched["category"]["categoryname"], "Desserts")
        self.assertEqual(patched["item_categoryid"], patched["category"]["categoryid"])

    async def test_variation_ids_survive_an_edit(self):
        doc = await self.build(new_item(variation=[{"name": "Regular", "price": 90}]))
        patched = await self.build(merge_patch(doc, {"itemname": "Renamed"}))
        self.assertEqual(patched["variation"][0]["id"], doc["variation"][0]["id"])


class SharedEditTest(DocumentTestCase):
    async def test_category_changes(self):
        fields = normalize_category_changes({"categoryname": "Idlis", "categoryrank": 2}, self.registry, "9534536")
        self.assertEqual(fields, {"categoryname": "Idlis", "categoryrank": "2"})
        with self.assertRaises(MenuConflict):
            normalize_category_changes({"categoryname": "coffee"}, self.registry, "9534536")
        with self.assertRaises(MenuValidationError):
            normalize_category_changes({"categoryid": "1", "bogus": 1}, self.registry, "9534536")
        idli, coffee = await self.build(new_item()), await self.build(new_item(item_categoryid="9534540"))
        self.assertTrue(apply_category_changes(idli, "9534536", fields))
        self.assertFalse(apply_category_changes(coffee, "9534536", fields))
        self.assertEqual(idli["category"]["categoryname"], "Idlis")
        self.assertEqual(idli["item_categoryid"], "9534536")

    async def test_tax_changes(self):
        fields = normalize_tax_changes({"tax": "9"})
        doc = await self.build(new_item())
        self.assertTrue(apply_tax_changes(doc, "459996", fields))
        self.assertEqual([t["tax"] for t in doc["taxes"]], ["9", "2.5"])
        with self.assertRaises(MenuValidationError):
            normalize_tax_changes({"tax": "101"})

    async def test_addon_group_changes_keep_item_ids(self):
        fields = await normalize_addon_group_changes({"addongroupitems": [
            {"addonitemid": "62917294", "addonitem_name": "Neer Chutney", "addonitem_price": 45},
            {"addonitem_name": "Coconut Chutney", "addonitem_price": "30"},
        ]}, self.allocate)
        items = fields["addongroupitems"]
        self.assertEqual([i["addonitemid"] for i in items], ["62917294", self.allocate.issued[0]])
        self.assertEqual(items[0]["addonitem_price"], "45.00")
        doc = await self.build(new_item(addon=[{"addon_group_id": "1912356"}]))
        self.assertTrue(apply_addon_group_changes(doc, "1912356", fields))
        self.assertEqual(len(doc["addongroups"][0]["addongroupitems"]), 2)


class ComposeTest(DocumentTestCase):
    async def test_availability_and_active_drive_the_kiosk(self):
        idli = await self.build(new_item())
        coffee = await self.build(new_item(itemname="Coffee", item_categoryid="9534540"))
        off = await self.build(new_item(itemname="Off everywhere", active="0"))
        rows = [ComposeRow(10, 1, 1, idli), ComposeRow(11, 0, 2, coffee), ComposeRow(12, 1, 3, off)]

        doc = compose(BANDRA, rows)
        self.assertEqual([i["itemid"] for i in doc["items"]], ["10"])
        self.assertEqual([c["categoryid"] for c in doc["categories"]], ["9534536"])
        self.assertNotIn("category", doc["items"][0])

        full = compose(BANDRA, rows, include_unavailable=True)
        self.assertEqual([(i["itemid"], i["active"]) for i in full["items"]], [("10", "1"), ("11", "0"), ("12", "0")])
        self.assertEqual([i["itemId"] for i in PetpoojaMapper(full).build()["items"]], ["10"])

    async def test_order_is_itemrank_then_creation(self):
        a = await self.build(new_item(itemname="A"))
        b = await self.build(new_item(itemname="B"))
        first = await self.build(new_item(itemname="First", itemrank=0))
        doc = compose(BANDRA, [ComposeRow(1, 1, 1, a), ComposeRow(2, 1, 2, b), ComposeRow(3, 1, 3, first)])
        self.assertEqual([i["itemname"] for i in doc["items"]], ["First", "A", "B"])

    async def test_categories_follow_categoryrank(self):
        coffee = await self.build(new_item(item_categoryid="9534540"))
        idli = await self.build(new_item())
        doc = compose(BANDRA, [ComposeRow(1, 1, 1, coffee), ComposeRow(2, 1, 2, idli)])
        self.assertEqual([c["categoryname"] for c in doc["categories"]], ["Idli", "Coffee"])


if __name__ == "__main__":
    unittest.main()
