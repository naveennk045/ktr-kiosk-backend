"""
Startup migrations for the temporary in-house menu (run by app.db.migrations at startup, once each).

0001_temp_menu_schema  creates temp_data, temp_items, their id sequences and stores.menu_source.
                       These tables are left out of create_all, so this is their only definition in SQL
                       (it mirrors app/db/models/temp_menu.py). Required: startup stops if it fails.
0002_temp_menu_seed    seeds every store once from its stored menus (source "menu_history"): the items
                       its kiosk serves today stay available, every older item is added unavailable.
                       Stores stay on Petpooja; switching one over is still PUT .../menu-source.
0003_temp_menu_item_order  numbers all items 1..n (itemrank) in the order the kiosk lists them now.
                       Petpooja gave every item itemrank 1, so the order rested on creation order and
                       an item changed for one store only (a new copy) would move to the end.
"""

import logging
from typing import Any, Dict, List

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logger import log_event
from app.db.migrations import Migration
from app.db.models.store import Store
from app.menu.constants import MENU_SOURCE_TEMP, TEMP_ITEM_ID_START, TEMP_MENU_REF_START
from app.menu.errors import MenuNotFound
from app.menu.service import MenuService

logger = logging.getLogger(__name__)

# Created by 0001 instead of Base.metadata.create_all (see app/main.py).
TEMP_MENU_TABLES = ("temp_data", "temp_items")

SCHEMA_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS temp_data (
        id          BIGSERIAL PRIMARY KEY,
        type        SMALLINT    NOT NULL,              -- TempDataType: 1 = ITEM_DATA
        data        JSONB       NOT NULL,
        version     INTEGER     NOT NULL DEFAULT 1,
        is_deleted  BOOLEAN     NOT NULL DEFAULT FALSE,
        created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
        created_by  INTEGER REFERENCES admin_users(id),
        updated_by  INTEGER REFERENCES admin_users(id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_temp_data_type_live ON temp_data (type) WHERE NOT is_deleted",
    # Key is (store_id, item_id): Petpooja outlets share item ids, and an item listed in several
    # stores keeps one id where it can.
    """
    CREATE TABLE IF NOT EXISTS temp_items (
        store_id      INTEGER     NOT NULL REFERENCES stores(id) ON DELETE CASCADE,
        item_id       BIGINT      NOT NULL,
        temp_data_id  BIGINT      NOT NULL REFERENCES temp_data(id) ON DELETE RESTRICT,
        availability  SMALLINT    NOT NULL DEFAULT 1,
        is_deleted    BOOLEAN     NOT NULL DEFAULT FALSE,
        created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
        created_by    INTEGER REFERENCES admin_users(id),
        updated_by    INTEGER REFERENCES admin_users(id),
        CONSTRAINT temp_items_pkey PRIMARY KEY (store_id, item_id),
        CONSTRAINT uq_temp_items_store_definition UNIQUE (store_id, temp_data_id),
        CONSTRAINT ck_temp_items_availability CHECK (availability IN (0, 1))
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_temp_items_store_live ON temp_items (store_id) WHERE NOT is_deleted",
    "CREATE INDEX IF NOT EXISTS ix_temp_items_temp_data_id ON temp_items (temp_data_id)",
    # New kiosk item ids start far above Petpooja's (~1.3e9); embedded ids (new categories, taxes,
    # add-on groups, variations) have their own range.
    f"CREATE SEQUENCE IF NOT EXISTS temp_items_item_id_seq START WITH {TEMP_ITEM_ID_START}",
    f"CREATE SEQUENCE IF NOT EXISTS temp_menu_ref_seq START WITH {TEMP_MENU_REF_START}",
    # Where each store's kiosk menu comes from: 'petpooja' (default) or 'temp'.
    "ALTER TABLE stores ADD COLUMN IF NOT EXISTS menu_source VARCHAR(16) NOT NULL DEFAULT 'petpooja'",
)


async def create_temp_menu_schema(session: AsyncSession) -> Dict[str, Any]:
    for statement in SCHEMA_STATEMENTS:
        await session.execute(text(statement))
    return {"tables": list(TEMP_MENU_TABLES), "columns": ["stores.menu_source"]}


async def seed_temp_menu(session: AsyncSession) -> Dict[str, Any]:
    service = MenuService(session, None, None)
    stores = (await session.execute(select(Store).order_by(Store.id))).scalars().all()
    results: List[Dict[str, Any]] = []
    for store in stores:
        entry: Dict[str, Any] = {"store_id": store.id, "store_code": store.store_code}
        if store.menu_source == MENU_SOURCE_TEMP:
            results.append({**entry, "skipped": "already uses the in-house menu"})
            continue
        try:
            report = await service.prepare_import(store, "menu_history", None, merge_across_stores=True)
        except MenuNotFound:
            results.append({**entry, "skipped": "no stored menu"})
            continue
        kiosk = report["current_kiosk"] or {}
        summary = {
            **entry,
            "rows_read": report["source"]["rows_read"],
            "items": report["items"],
            "availability": report["availability"],
            "kiosk_unchanged": kiosk.get("identical"),
            "kiosk_differences": kiosk.get("differences", [])[:20],
            "warnings": report["warnings"][:20],
        }
        results.append(summary)
        log_event(
            logger, "menu.seeded",
            f"{store.store_code}: seeded {report['availability']['available']} available and "
            f"{report['availability']['unavailable']} unavailable items from {len(summary['rows_read'])} menu rows",
            level=logging.INFO if kiosk.get("identical") is not False else logging.WARNING,
            store_id=store.id, items=report["items"], availability=report["availability"],
            kiosk_unchanged=kiosk.get("identical"), kiosk_differences=summary["kiosk_differences"],
        )
    return {"stores": results}


async def number_item_order(session: AsyncSession) -> Dict[str, Any]:
    changed = await MenuService(session, None, None).renumber_item_ranks()
    log_event(logger, "menu.item_order_numbered", f"Numbered the display order of {changed} menu items",
              items_changed=changed)
    return {"items_renumbered": changed}


TEMP_MENU_MIGRATIONS = [
    Migration("0001_temp_menu_schema", create_temp_menu_schema, required=True),
    Migration("0002_temp_menu_seed", seed_temp_menu),
    Migration("0003_temp_menu_item_order", number_item_order),
]
