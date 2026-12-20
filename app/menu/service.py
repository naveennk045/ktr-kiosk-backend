"""
MenuService: every read and write of the temporary menu (docs/temp-menu-management.md).

Writes commit first, then clear the catalog cache of the affected stores, so a reader can't cache
the old menu again after the change.
"""

from __future__ import annotations

import copy
import logging
from collections import Counter, defaultdict
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import redis.asyncio as redis
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logger import log_event
from app.db.models.menu import Menu
from app.db.models.store import Store
from app.db.models.temp_menu import TEMP_ITEM_ID_SEQ, TEMP_MENU_REF_SEQ, TempData, TempItem
from app.menu.cache import invalidate_catalog_cache
from app.menu.composer import build_menu_document
from app.menu.constants import (
    KIOSK_MENU_PROVIDERS,
    LIVE_MENU_MASTER_ROW_ID,
    LIVE_MENU_PROVIDER,
    MENU_SOURCE_TEMP,
    TempDataType,
)
from app.menu.document import (
    ComposeRow,
    Registry,
    apply_addon_group_changes,
    apply_category_changes,
    apply_tax_changes,
    build_item_document,
    is_live,
    merge_patch,
    norm_name,
    normalize_addon_group_changes,
    normalize_category_changes,
    normalize_tax_changes,
    renumbered_item_ranks,
    sort_rows,
    _rank_key,
)
from app.menu.errors import MenuBadRequest, MenuConflict, MenuNotFound
from app.menu.import_plan import ExistingDefinition, merge_menu_history, plan_import
from app.menu.parity import catalog_differences
from app.services.store_cache import invalidate_store_cache

logger = logging.getLogger(__name__)

ITEM = int(TempDataType.ITEM_DATA)


def _item_id(value: Any) -> Optional[int]:
    text = str(value).strip()
    return int(text) if text.isdigit() else None


class MenuService:
    def __init__(self, db: AsyncSession, redis_client: Optional[redis.Redis], admin_user_id: Optional[int]):
        self.db = db
        self.redis = redis_client
        self.user_id = admin_user_id

    # ------------------------------------------------------------------ helpers
    async def _allocate_ref(self) -> str:
        return str(await self.db.scalar(select(TEMP_MENU_REF_SEQ.next_value())))

    async def _next_item_id(self) -> int:
        return int(await self.db.scalar(select(TEMP_ITEM_ID_SEQ.next_value())))

    async def _live_definitions(self, lock: bool = False) -> List[TempData]:
        stmt = select(TempData).where(TempData.type == ITEM, TempData.is_deleted.is_(False)).order_by(TempData.id)
        if lock:
            stmt = stmt.with_for_update()
        return list((await self.db.execute(stmt)).scalars().all())

    async def _registry(self) -> Registry:
        rows = (await self.db.execute(
            select(TempData.data)
            .where(TempData.type == ITEM, TempData.is_deleted.is_(False))
            .order_by(TempData.id)
        )).scalars().all()
        return Registry.from_documents(rows)

    async def _definition(self, definition_id: int, lock: bool = False) -> TempData:
        stmt = select(TempData).where(
            TempData.id == definition_id, TempData.type == ITEM, TempData.is_deleted.is_(False)
        )
        if lock:
            stmt = stmt.with_for_update()
        row = (await self.db.execute(stmt)).scalar_one_or_none()
        if row is None:
            raise MenuNotFound(f"Item {definition_id} not found")
        return row

    async def _listings(self, definition_ids: Sequence[int],
                        include_deleted: bool = False) -> Dict[int, List[Tuple[TempItem, Store]]]:
        out: Dict[int, List[Tuple[TempItem, Store]]] = defaultdict(list)
        if not definition_ids:
            return out
        stmt = (
            select(TempItem, Store)
            .join(Store, Store.id == TempItem.store_id)
            .where(TempItem.temp_data_id.in_(list(definition_ids)))
            .order_by(TempItem.store_id)
        )
        if not include_deleted:
            stmt = stmt.where(TempItem.is_deleted.is_(False))
        for item, store in (await self.db.execute(stmt)).all():
            out[item.temp_data_id].append((item, store))
        return out

    async def _stores_listing(self, definition_ids: Iterable[int]) -> List[int]:
        ids = list(set(definition_ids))
        if not ids:
            return []
        rows = await self.db.execute(
            select(TempItem.store_id).where(TempItem.temp_data_id.in_(ids)).distinct()
        )
        return [r[0] for r in rows.all()]

    def _touch(self, row: Any) -> None:
        row.updated_at = func.now()
        row.updated_by = self.user_id

    @staticmethod
    def _check_version(row: TempData, version: int) -> None:
        if row.version != version:
            raise MenuConflict(
                "This item was changed by someone else. Reload and try again.",
                current_version=row.version,
            )

    async def _finish(self, store_ids: Iterable[int]) -> None:
        await self.db.commit()
        await invalidate_catalog_cache(self.redis, store_ids)

    @staticmethod
    def _definition_out(row: TempData, listings: List[Tuple[TempItem, Store]]) -> Dict[str, Any]:
        return {
            "definition_id": row.id,
            "version": row.version,
            "is_deleted": row.is_deleted,
            "data": row.data,
            "stores": [
                {
                    "store_id": store.id,
                    "store_code": store.store_code,
                    "item_id": str(item.item_id),
                    "availability": item.availability,
                }
                for item, store in listings
                if not item.is_deleted
            ],
            "created_at": row.created_at,
            "updated_at": row.updated_at,
            "created_by": row.created_by,
            "updated_by": row.updated_by,
        }

    @staticmethod
    def _store_item_out(store: Store, item: TempItem, definition: TempData) -> Dict[str, Any]:
        row = ComposeRow(item.item_id, item.availability, definition.id, definition.data)
        return {
            "store_id": store.id,
            "store_code": store.store_code,
            "item_id": str(item.item_id),
            "definition_id": definition.id,
            "availability": item.availability,
            "live": is_live(row),
            "version": definition.version,
            "data": definition.data,
            "updated_at": item.updated_at,
            "updated_by": item.updated_by,
        }

    async def _fresh(self, *rows: Any) -> None:
        for row in rows:
            await self.db.refresh(row)

    # ------------------------------------------------------------------ item definitions
    async def list_definitions(self, store: Optional[Store] = None, category_id: Optional[str] = None,
                               q: Optional[str] = None, include_deleted: bool = False) -> List[Dict[str, Any]]:
        stmt = select(TempData).where(TempData.type == ITEM).order_by(TempData.id)
        if not include_deleted:
            stmt = stmt.where(TempData.is_deleted.is_(False))
        rows = list((await self.db.execute(stmt)).scalars().all())
        listings = await self._listings([r.id for r in rows])
        out = []
        needle = norm_name(q) if q else None
        for row in rows:
            if category_id and str(row.data.get("item_categoryid")) != str(category_id):
                continue
            if needle and needle not in norm_name(row.data.get("itemname")):
                continue
            if store is not None and not any(s.id == store.id for _, s in listings[row.id]):
                continue
            out.append(self._definition_out(row, listings[row.id]))
        out.sort(key=lambda d: (_rank_key(d["data"].get("itemrank")), d["definition_id"]))
        return out

    async def get_definition(self, definition_id: int) -> Dict[str, Any]:
        row = await self._definition(definition_id)
        return self._definition_out(row, (await self._listings([row.id]))[row.id])

    async def create_definition(self, data: Dict[str, Any], stores: List[Tuple[Store, int]]) -> Dict[str, Any]:
        if len({s.id for s, _ in stores}) != len(stores):
            raise MenuBadRequest("A store is listed twice")
        doc = await build_item_document(data, await self._registry(), self._allocate_ref)
        row = TempData(type=ITEM, data=doc, created_by=self.user_id, updated_by=self.user_id)
        self.db.add(row)
        await self.db.flush()
        item_id = await self._next_item_id()
        for store, availability in stores:
            self.db.add(TempItem(
                store_id=store.id, item_id=item_id, temp_data_id=row.id, availability=availability,
                created_by=self.user_id, updated_by=self.user_id,
            ))
        await self._finish([s.id for s, _ in stores])
        log_event(logger, "menu.item_created", f'Menu item "{doc["itemname"]}" created',
                  definition_id=row.id, item_id=item_id, store_ids=[s.id for s, _ in stores])
        return await self.get_definition(row.id)

    async def _save_definition(self, row: TempData, doc: Dict[str, Any], event: str) -> Dict[str, Any]:
        row.data = doc
        row.version = row.version + 1
        self._touch(row)
        store_ids = await self._stores_listing([row.id])
        await self._finish(store_ids)
        log_event(logger, event, f'Menu item "{doc["itemname"]}" updated', definition_id=row.id,
                  version=row.version, store_ids=store_ids)
        return await self.get_definition(row.id)

    async def replace_definition(self, definition_id: int, data: Dict[str, Any], version: int) -> Dict[str, Any]:
        row = await self._definition(definition_id, lock=True)
        self._check_version(row, version)
        doc = await build_item_document(data, await self._registry(), self._allocate_ref)
        return await self._save_definition(row, doc, "menu.item_replaced")

    async def patch_definition(self, definition_id: int, patch: Dict[str, Any], version: int) -> Dict[str, Any]:
        row = await self._definition(definition_id, lock=True)
        self._check_version(row, version)
        doc = await build_item_document(merge_patch(row.data, patch), await self._registry(), self._allocate_ref)
        return await self._save_definition(row, doc, "menu.item_updated")

    async def delete_definition(self, definition_id: int) -> Dict[str, Any]:
        row = await self._definition(definition_id, lock=True)
        row.is_deleted = True
        row.version = row.version + 1
        self._touch(row)
        store_ids = await self._stores_listing([row.id])
        await self.db.execute(
            update(TempItem)
            .where(TempItem.temp_data_id == row.id, TempItem.is_deleted.is_(False))
            .values(is_deleted=True, updated_at=func.now(), updated_by=self.user_id)
        )
        await self._finish(store_ids)
        log_event(logger, "menu.item_deleted", f'Menu item "{row.data.get("itemname")}" deleted',
                  definition_id=row.id, store_ids=store_ids)
        return {"definition_id": row.id, "deleted": True}

    async def split_definition(self, definition_id: int, stores: List[Store],
                               overrides: Dict[str, Any]) -> Dict[str, Any]:
        row = await self._definition(definition_id, lock=True)
        listed = {store.id: item for item, store in (await self._listings([row.id]))[row.id]}
        chosen = {s.id for s in stores}
        not_listed = [s.store_code for s in stores if s.id not in listed]
        if not_listed:
            raise MenuBadRequest(f"Item {definition_id} is not listed in {', '.join(not_listed)}")
        if chosen == set(listed):
            raise MenuBadRequest("Every store that lists this item was chosen; edit the item instead")
        doc = await build_item_document(merge_patch(row.data, overrides), await self._registry(), self._allocate_ref)
        new_row = TempData(type=ITEM, data=doc, created_by=self.user_id, updated_by=self.user_id)
        self.db.add(new_row)
        await self.db.flush()
        for store_id in chosen:
            item = listed[store_id]
            item.temp_data_id = new_row.id
            self._touch(item)
        await self._finish(chosen)
        log_event(logger, "menu.item_split", f'Menu item "{doc["itemname"]}" split for stores {sorted(chosen)}',
                  definition_id=row.id, new_definition_id=new_row.id, store_ids=sorted(chosen))
        return await self.get_definition(new_row.id)

    async def renumber_item_ranks(self) -> int:
        """Numbers all items 1..n in their current order (see renumbered_item_ranks).
        Doesn't commit. Returns how many items changed."""
        rows = await self._live_definitions(lock=True)
        changes = renumbered_item_ranks((r.id, r.data) for r in rows)
        for row in rows:
            if row.id in changes:
                row.data = {**row.data, "itemrank": changes[row.id]}
                row.version = row.version + 1
                self._touch(row)
        await self.db.flush()
        return len(changes)

    # ------------------------------------------------------------------ store menu
    async def _store_rows(self, store: Store) -> List[Tuple[TempItem, TempData]]:
        stmt = (
            select(TempItem, TempData)
            .join(TempData, TempData.id == TempItem.temp_data_id)
            .where(
                TempItem.store_id == store.id,
                TempItem.is_deleted.is_(False),
                TempData.is_deleted.is_(False),
                TempData.type == ITEM,
            )
        )
        return list((await self.db.execute(stmt)).all())

    async def list_store_items(self, store: Store, category_id: Optional[str] = None,
                               availability: Optional[int] = None) -> List[Dict[str, Any]]:
        pairs = await self._store_rows(store)
        by_key = {(item.item_id, item.temp_data_id): (item, definition) for item, definition in pairs}
        ordered = sort_rows(ComposeRow(i.item_id, i.availability, d.id, d.data) for i, d in pairs)
        out = []
        for row in ordered:
            item, definition = by_key[(row.item_id, row.definition_id)]
            if category_id and str(definition.data.get("item_categoryid")) != str(category_id):
                continue
            if availability is not None and item.availability != availability:
                continue
            out.append(self._store_item_out(store, item, definition))
        return out

    async def _store_item(self, store: Store, item_id: Any, lock: bool = False) -> Tuple[TempItem, TempData]:
        parsed = _item_id(item_id)
        if parsed is not None:
            stmt = (
                select(TempItem, TempData)
                .join(TempData, TempData.id == TempItem.temp_data_id)
                .where(
                    TempItem.store_id == store.id,
                    TempItem.item_id == parsed,
                    TempItem.is_deleted.is_(False),
                    TempData.is_deleted.is_(False),
                )
            )
            if lock:
                stmt = stmt.with_for_update(of=TempItem)
            found = (await self.db.execute(stmt)).first()
            if found:
                return found[0], found[1]
        raise MenuNotFound(f"Item {item_id} is not on the {store.store_code} menu")

    async def add_to_store(self, store: Store, definition_id: int, availability: int) -> Dict[str, Any]:
        definition = await self._definition(definition_id)
        existing = (await self.db.execute(
            select(TempItem).where(TempItem.store_id == store.id, TempItem.temp_data_id == definition.id)
        )).scalar_one_or_none()
        if existing is not None and not existing.is_deleted:
            raise MenuConflict(f"Item {definition_id} is already on the {store.store_code} menu",
                               item_id=str(existing.item_id))
        if existing is not None:
            existing.is_deleted = False
            existing.availability = availability
            self._touch(existing)
            item = existing
        else:
            taken = set((await self.db.execute(
                select(TempItem.item_id).where(TempItem.store_id == store.id)
            )).scalars().all())
            other_ids = (await self.db.execute(
                select(TempItem.item_id).where(TempItem.temp_data_id == definition.id).order_by(TempItem.store_id)
            )).scalars().all()
            # Same kiosk id as in the other stores where possible (simpler analytics).
            item_id = next((i for i in other_ids if i not in taken), None) or await self._next_item_id()
            item = TempItem(store_id=store.id, item_id=item_id, temp_data_id=definition.id,
                            availability=availability, created_by=self.user_id, updated_by=self.user_id)
            self.db.add(item)
        await self._finish([store.id])
        await self._fresh(item)
        log_event(logger, "menu.item_listed", f"Item {item.item_id} listed in {store.store_code}",
                  store_id=store.id, item_id=item.item_id, definition_id=definition.id)
        return self._store_item_out(store, item, definition)

    async def set_availability(self, store: Store, item_id: Any, availability: int) -> Dict[str, Any]:
        item, definition = await self._store_item(store, item_id, lock=True)
        item.availability = availability
        self._touch(item)
        await self._finish([store.id])
        await self._fresh(item)
        log_event(logger, "menu.availability_changed",
                  f"{definition.data.get('itemname')} {'available' if availability else 'unavailable'} in {store.store_code}",
                  store_id=store.id, item_id=item.item_id, availability=availability)
        return self._store_item_out(store, item, definition)

    async def bulk_availability(self, store: Store, item_ids: List[str], availability: int) -> Dict[str, Any]:
        wanted = {raw: _item_id(raw) for raw in item_ids}
        numeric = {v for v in wanted.values() if v is not None}
        rows = (await self.db.execute(
            select(TempItem)
            .join(TempData, TempData.id == TempItem.temp_data_id)
            .where(
                TempItem.store_id == store.id,
                TempItem.item_id.in_(sorted(numeric) or [-1]),
                TempItem.is_deleted.is_(False),
                TempData.is_deleted.is_(False),
            )
            .with_for_update(of=TempItem)
        )).scalars().all()
        found = {r.item_id for r in rows}
        for row in rows:
            row.availability = availability
            self._touch(row)
        await self._finish([store.id])
        log_event(logger, "menu.availability_changed", f"{len(rows)} item(s) set to {availability} in {store.store_code}",
                  store_id=store.id, item_ids=sorted(found), availability=availability)
        return {"updated": len(rows), "not_found": [raw for raw, v in wanted.items() if v not in found]}

    async def remove_from_store(self, store: Store, item_id: Any) -> Dict[str, Any]:
        item, definition = await self._store_item(store, item_id, lock=True)
        item.is_deleted = True
        self._touch(item)
        await self._finish([store.id])
        log_event(logger, "menu.item_unlisted", f"Item {item.item_id} removed from {store.store_code}",
                  store_id=store.id, item_id=item.item_id, definition_id=definition.id)
        return {"store_id": store.id, "item_id": str(item.item_id), "removed": True}

    async def apply_live_selection(self, store: Store, item_ids: Iterable[Any]) -> Dict[str, Any]:
        """ktr-one LiveMenuPage: posted items become available, the store's other items unavailable."""
        selected = {v for v in (_item_id(i) for i in item_ids) if v is not None}
        pairs = await self._store_rows(store)
        on = off = 0
        for item, _ in pairs:
            new = 1 if item.item_id in selected else 0
            if item.availability != new:
                item.availability = new
                self._touch(item)
            on += new
            off += 1 - new
        unknown = sorted(selected - {item.item_id for item, _ in pairs})
        await self._finish([store.id])
        log_event(logger, "menu.availability_changed", f"Live menu saved for {store.store_code}: {on} on, {off} off",
                  store_id=store.id, available=on, unavailable=off)
        return {"available": on, "unavailable": off, "unknown_item_ids": [str(i) for i in unknown]}

    async def menu_document(self, store: Store, include_unavailable: bool = False) -> Dict[str, Any]:
        return await build_menu_document(self.db, store, include_unavailable=include_unavailable)

    async def set_menu_source(self, store: Store, menu_source: str) -> Dict[str, Any]:
        if menu_source == MENU_SOURCE_TEMP and not await self._store_rows(store):
            raise MenuConflict(
                f"{store.store_code} has no items in the in-house menu yet. Import its Petpooja menu first."
            )
        previous = store.menu_source
        store.menu_source = menu_source
        out = {"store_id": store.id, "store_code": store.store_code, "menu_source": menu_source}
        await self._finish([store.id])
        if self.redis is not None:
            await invalidate_store_cache(self.redis, out["store_id"])
        log_event(logger, "menu.source_changed", f"{out['store_code']} menu source {previous} → {menu_source}",
                  store_id=out["store_id"], previous=previous, menu_source=menu_source)
        return out

    # ------------------------------------------------------------------ shared categories / taxes / add-on groups
    async def _shared_lookup(self) -> Tuple[List[TempData], Registry]:
        rows = await self._live_definitions()
        return rows, Registry.from_documents(r.data for r in rows)

    async def list_categories(self) -> List[Dict[str, Any]]:
        rows, registry = await self._shared_lookup()
        counts = Counter(str(r.data.get("item_categoryid")) for r in rows)
        cats = [{**c, "item_count": counts[cid]} for cid, c in registry.categories.items()]
        return sorted(cats, key=lambda c: (_rank_key(c.get("categoryrank")), norm_name(c.get("categoryname"))))

    async def list_taxes(self) -> List[Dict[str, Any]]:
        rows, registry = await self._shared_lookup()
        counts = Counter(str(t.get("taxid")) for r in rows for t in r.data.get("taxes") or [])
        return [{**t, "item_count": counts[tid]} for tid, t in registry.taxes.items()]

    async def list_addon_groups(self) -> List[Dict[str, Any]]:
        rows, registry = await self._shared_lookup()
        counts = Counter(str(g.get("addongroupid")) for r in rows for g in r.data.get("addongroups") or [])
        return [{**g, "item_count": counts[gid]} for gid, g in registry.addongroups.items()]

    async def _apply_shared_edit(self, rows: List[TempData], apply, key: str, changes: Dict[str, Any],
                                 event: str, label: str) -> int:
        changed_ids = []
        for row in rows:
            doc = copy.deepcopy(row.data)
            if apply(doc, key, changes):
                row.data = doc
                row.version = row.version + 1
                self._touch(row)
                changed_ids.append(row.id)
        store_ids = await self._stores_listing(changed_ids)
        await self._finish(store_ids)
        log_event(logger, event, f"{label} {key} updated on {len(changed_ids)} item(s)",
                  shared_id=key, changes=changes, definition_ids=changed_ids)
        return len(changed_ids)

    async def patch_category(self, category_id: str, changes: Dict[str, Any]) -> Dict[str, Any]:
        rows = await self._live_definitions(lock=True)
        registry = Registry.from_documents(r.data for r in rows)
        current = registry.categories.get(category_id)
        if current is None:
            raise MenuNotFound(f"Category {category_id} not found")
        fields = normalize_category_changes(changes, registry, category_id)
        value = {**current, **fields}
        count = await self._apply_shared_edit(rows, apply_category_changes, category_id, fields,
                                              "menu.category_updated", "Category")
        return {"id": category_id, "value": value, "items_updated": count}

    async def patch_tax(self, tax_id: str, changes: Dict[str, Any]) -> Dict[str, Any]:
        rows = await self._live_definitions(lock=True)
        registry = Registry.from_documents(r.data for r in rows)
        current = registry.taxes.get(tax_id)
        if current is None:
            raise MenuNotFound(f"Tax {tax_id} not found")
        fields = normalize_tax_changes(changes)
        value = {**current, **fields}
        count = await self._apply_shared_edit(rows, apply_tax_changes, tax_id, fields, "menu.tax_updated", "Tax")
        return {"id": tax_id, "value": value, "items_updated": count}

    async def patch_addon_group(self, group_id: str, changes: Dict[str, Any]) -> Dict[str, Any]:
        rows = await self._live_definitions(lock=True)
        registry = Registry.from_documents(r.data for r in rows)
        current = registry.addongroups.get(group_id)
        if current is None:
            raise MenuNotFound(f"Add-on group {group_id} not found")
        fields = await normalize_addon_group_changes(changes, self._allocate_ref)
        value = {**current, **fields}
        count = await self._apply_shared_edit(rows, apply_addon_group_changes, group_id, fields,
                                              "menu.addon_group_updated", "Add-on group")
        return {"id": group_id, "value": value, "items_updated": count}

    # ------------------------------------------------------------------ import
    async def _latest_menu_row(self, store_id: int, providers: Sequence[str]) -> Optional[Menu]:
        return (await self.db.execute(
            select(Menu)
            .where(Menu.store_id == store_id, Menu.provider.in_(list(providers)))
            .order_by(Menu.id.desc())
            .limit(1)
        )).scalar_one_or_none()

    async def _menu_history(self, store_id: int) -> List[Menu]:
        """
        Every menu row the store's kiosk has served, newest first (the first is what it serves today).
        A store that used LiveMenuPage picked its items from the master row, so that row comes last.
        """
        rows = list((await self.db.execute(
            select(Menu)
            .where(Menu.store_id == store_id, Menu.provider.in_(list(KIOSK_MENU_PROVIDERS)))
            .order_by(Menu.id.desc())
        )).scalars().all())
        uses_live_menu = any(r.provider == LIVE_MENU_PROVIDER for r in rows)
        if uses_live_menu and all(r.id != LIVE_MENU_MASTER_ROW_ID for r in rows):
            master = await self.db.get(Menu, LIVE_MENU_MASTER_ROW_ID)
            if master is not None and isinstance(master.data, dict):
                rows.append(master)
        return rows

    async def prepare_import(self, store: Store, source: str, menu: Optional[Dict[str, Any]],
                             merge_across_stores: bool, menu_row_id: Optional[int] = None,
                             dry_run: bool = False) -> Dict[str, Any]:
        """Writes the import into the session (flushed, not committed) and returns its report."""
        store_id, store_code, store_source = store.id, store.store_code, store.menu_source
        source_info: Dict[str, Any] = {"type": source}
        menu_row: Optional[Menu] = None
        if source == "latest_menu_row":
            menu_row = await self._latest_menu_row(store_id, ["petpooja"])
            if menu_row is None:
                raise MenuNotFound(f"No Petpooja menu stored for {store_code}")
        elif source == "menu_row":
            if menu_row_id is None:
                raise MenuBadRequest('Send menu_row_id when source is "menu_row"')
            menu_row = await self.db.get(Menu, menu_row_id)
            if menu_row is None or menu_row.store_id != store_id:
                raise MenuNotFound(f"Menu row {menu_row_id} not found for {store_code}")
        elif source == "menu_history":
            history = await self._menu_history(store_id)
            if not history:
                raise MenuNotFound(f"No menu stored for {store_code}")
            menu, counts = merge_menu_history(history[0].data, [r.data for r in history[1:]])
            source_info.update(menu_row_id=history[0].id, provider=history[0].provider,
                               received_at=history[0].created_at.isoformat(),
                               rows_read=[r.id for r in history], **counts)
        elif menu is None:
            raise MenuBadRequest('Send the Petpooja menu JSON in "menu" when source is "payload"')
        if menu_row is not None:
            menu = menu_row.data
            source_info.update(menu_row_id=menu_row.id, provider=menu_row.provider,
                               received_at=menu_row.created_at.isoformat())
        # What the kiosk serves today (CatalogService tier 2), to show what changes at cutover.
        kiosk_row = await self._latest_menu_row(store_id, list(KIOSK_MENU_PROVIDERS))
        kiosk_menu = (kiosk_row.id, kiosk_row.provider, kiosk_row.data) if kiosk_row is not None else None
        if not isinstance(menu, dict) or not isinstance(menu.get("items"), list):
            raise MenuBadRequest("The menu must be a Petpooja menu object with an items list")

        definitions = await self._live_definitions(lock=True)
        listings = await self._listings([d.id for d in definitions])
        existing = [
            ExistingDefinition(d.id, d.data, {store.id for _, store in listings[d.id]}) for d in definitions
        ]
        taken = set((await self.db.execute(
            select(TempItem.item_id).where(TempItem.store_id == store_id)
        )).scalars().all())
        plan = await plan_import(
            menu, store_id, Registry.from_documents(d.data for d in definitions), existing, taken,
            merge_across_stores, self._allocate_ref,
        )

        new_rows = [TempData(type=ITEM, data=doc, created_by=self.user_id, updated_by=self.user_id)
                    for doc in plan.new_definitions]
        self.db.add_all(new_rows)
        await self.db.flush()
        for listing in plan.listings:
            definition_id = (new_rows[listing.new_definition_index].id
                             if listing.new_definition_index is not None else listing.existing_definition_id)
            self.db.add(TempItem(
                store_id=store_id, item_id=listing.item_id, temp_data_id=definition_id,
                availability=listing.availability, created_by=self.user_id, updated_by=self.user_id,
            ))
        await self.db.flush()

        rebuilt = await build_menu_document(self.db, store)
        differences = catalog_differences(menu, rebuilt)
        if store_source == MENU_SOURCE_TEMP:
            current_kiosk: Optional[Dict[str, Any]] = {"note": f"{store_code} already uses the in-house menu"}
        elif kiosk_menu is None:
            current_kiosk = None
        else:
            kiosk_diffs = catalog_differences(kiosk_menu[2], rebuilt)
            current_kiosk = {"menu_row_id": kiosk_menu[0], "provider": kiosk_menu[1],
                             "identical": not kiosk_diffs, "differences": kiosk_diffs}
        available = sum(1 for listing in plan.listings if listing.availability == 1)
        return {
            "store_id": store_id,
            "store_code": store_code,
            "dry_run": dry_run,
            "source": source_info,
            **plan.report,
            "availability": {"available": available, "unavailable": len(plan.listings) - available},
            "parity": {"identical": not differences, "differences": differences},
            "current_kiosk": current_kiosk,
        }

    async def import_menu(self, store: Store, source: str, menu: Optional[Dict[str, Any]],
                          merge_across_stores: bool, dry_run: bool,
                          menu_row_id: Optional[int] = None) -> Dict[str, Any]:
        store_id, store_code = store.id, store.store_code
        report = await self.prepare_import(store, source, menu, merge_across_stores, menu_row_id, dry_run)
        if dry_run:
            await self.db.rollback()
        else:
            await self._finish([store_id])
        log_event(logger, "menu.imported", f"Menu import for {store_code} ({'dry run' if dry_run else 'applied'})",
                  store_id=store_id, dry_run=dry_run, items=report["items"],
                  parity_identical=report["parity"]["identical"])
        return report
