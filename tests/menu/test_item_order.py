"""
Item order on the kiosk (migration 0003_temp_menu_item_order): Petpooja gives every item itemrank 1,
so the order rests on definition ids until items are numbered 1..n.

Run: .venv/bin/python -m unittest discover -s tests -t .
"""

import copy
import dataclasses
import unittest

from app.menu.document import Registry, renumbered_item_ranks
from app.menu.import_plan import plan_import
from app.menu.parity import catalog_differences
from tests.menu.helpers import BANDRA, Allocator, compose, load_menu, rows_for


def numbered(rows):
    changes = renumbered_item_ranks((r.definition_id, r.data) for r in rows)
    return [
        dataclasses.replace(r, data={**r.data, "itemrank": changes[r.definition_id]}) if r.definition_id in changes else r
        for r in rows
    ], changes


def split_first_item(rows, new_definition_id=1000, **overrides):
    """What "only this store" does: the listing moves to a new definition (a higher id)."""
    first = rows[0]
    copy_row = dataclasses.replace(first, definition_id=new_definition_id, data={**copy.deepcopy(first.data), **overrides})
    return [copy_row, *rows[1:]]


class ItemOrderTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.menu = load_menu()
        plan = await plan_import(self.menu, BANDRA.id, Registry(), [], set(), True, Allocator())
        self.rows = rows_for(plan)

    def test_petpooja_ranks_tie(self):
        self.assertEqual({r.data["itemrank"] for r in self.rows}, {"1"})

    def test_numbering_keeps_the_kiosk_identical(self):
        rows, changes = numbered(self.rows)
        self.assertTrue(changes)
        self.assertEqual(catalog_differences(self.menu, compose(BANDRA, rows)), [])
        # 1..n in the menu's own order (Petpooja's list interleaves categories).
        self.assertEqual([int(r.data["itemrank"]) for r in rows], list(range(1, len(rows) + 1)))

    def test_numbering_is_stable(self):
        rows, _ = numbered(self.rows)
        self.assertEqual(renumbered_item_ranks((r.definition_id, r.data) for r in rows), {})

    def test_a_split_copy_keeps_its_place_once_numbered(self):
        rows, _ = numbered(self.rows)
        split = split_first_item(rows, price="999.00")
        differences = catalog_differences(self.menu, compose(BANDRA, split))
        self.assertNotIn("item order differs", differences)
        self.assertEqual(len(differences), 1)  # only the price
        self.assertIn("differs in price", differences[0])

    def test_without_numbering_a_split_copy_moves(self):
        split = split_first_item(self.rows)
        self.assertIn("item order differs", catalog_differences(self.menu, compose(BANDRA, split)))


if __name__ == "__main__":
    unittest.main()
