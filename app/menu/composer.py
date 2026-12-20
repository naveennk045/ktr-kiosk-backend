"""Loads a store's listed items and builds its Petpooja-shaped menu document."""

from typing import Any, Dict, List

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models.store import Store
from app.db.models.temp_menu import TempData, TempItem
from app.menu.constants import TempDataType
from app.menu.document import ComposeRow, StoreInfo, compose_menu_document


async def load_compose_rows(db: AsyncSession, store_id: int) -> List[ComposeRow]:
    stmt = (
        select(TempItem.item_id, TempItem.availability, TempData.id, TempData.data)
        .join(TempData, TempData.id == TempItem.temp_data_id)
        .where(
            TempItem.store_id == store_id,
            TempItem.is_deleted.is_(False),
            TempData.is_deleted.is_(False),
            TempData.type == int(TempDataType.ITEM_DATA),
        )
    )
    return [
        ComposeRow(item_id=int(item_id), availability=int(availability), definition_id=int(def_id), data=data)
        for item_id, availability, def_id, data in (await db.execute(stmt)).all()
    ]


async def build_menu_document(db: AsyncSession, store: Store, include_unavailable: bool = False) -> Dict[str, Any]:
    rows = await load_compose_rows(db, store.id)
    info = StoreInfo(id=store.id, name=store.store_name, code=store.store_code)
    return compose_menu_document(info, rows, include_unavailable=include_unavailable)
