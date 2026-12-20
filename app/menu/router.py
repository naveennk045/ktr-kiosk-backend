"""
/admin/menu: temporary in-house menu management (admin only). See docs/temp-menu-management.md §7.

``{store}`` is a numeric store id or a store_code (KTR-BANDRA). Item ``data`` is the Petpooja item node.
"""

from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import AdminSession, require_admin
from app.core.dependencies import get_db, resolve_active_store
from app.db.models.store import Store
from app.menu.schemas import (
    AddToStoreRequest,
    AvailabilityRequest,
    BulkAvailabilityOut,
    BulkAvailabilityRequest,
    DefinitionOut,
    ImportRequest,
    ItemCreateRequest,
    ItemPatchRequest,
    ItemReplaceRequest,
    MenuSourceOut,
    MenuSourceRequest,
    SharedEditOut,
    SplitRequest,
    StoreItemOut,
)
from app.menu.service import MenuService

router = APIRouter(prefix="/admin/menu", tags=["menu"], dependencies=[Depends(require_admin)])


async def get_menu_service(
    request: Request,
    db: AsyncSession = Depends(get_db),
    session: AdminSession = Depends(require_admin),
) -> MenuService:
    return MenuService(db, getattr(request.app.state, "redis_client", None), session.user.id)


async def path_store(store: str, db: AsyncSession = Depends(get_db)) -> Store:
    return await resolve_active_store(db, store)


# ------------------------------------------------------------------ item definitions
@router.get("/items", response_model=List[DefinitionOut])
async def list_items(
    store: Optional[str] = Query(None, description="Only items listed in this store"),
    category_id: Optional[str] = None,
    q: Optional[str] = Query(None, description="Search in item names"),
    include_deleted: bool = False,
    db: AsyncSession = Depends(get_db),
    service: MenuService = Depends(get_menu_service),
):
    store_row = await resolve_active_store(db, store) if store else None
    return await service.list_definitions(store_row, category_id, q, include_deleted)


@router.post("/items", response_model=DefinitionOut, status_code=201)
async def create_item(
    body: ItemCreateRequest,
    db: AsyncSession = Depends(get_db),
    service: MenuService = Depends(get_menu_service),
):
    stores = [(await resolve_active_store(db, s.store), s.availability) for s in body.stores]
    return await service.create_definition(body.data, stores)


@router.get("/items/{definition_id}", response_model=DefinitionOut)
async def get_item(definition_id: int, service: MenuService = Depends(get_menu_service)):
    return await service.get_definition(definition_id)


@router.put("/items/{definition_id}", response_model=DefinitionOut)
async def replace_item(definition_id: int, body: ItemReplaceRequest,
                       service: MenuService = Depends(get_menu_service)):
    return await service.replace_definition(definition_id, body.data, body.version)


@router.patch("/items/{definition_id}", response_model=DefinitionOut)
async def patch_item(definition_id: int, body: ItemPatchRequest,
                     service: MenuService = Depends(get_menu_service)):
    """Merge top-level keys (e.g. ``{"price": "170.00"}``). Applies to every store listing the item."""
    return await service.patch_definition(definition_id, body.data, body.version)


@router.delete("/items/{definition_id}")
async def delete_item(definition_id: int, service: MenuService = Depends(get_menu_service)):
    return await service.delete_definition(definition_id)


@router.post("/items/{definition_id}/split", response_model=DefinitionOut, status_code=201)
async def split_item(
    definition_id: int,
    body: SplitRequest,
    db: AsyncSession = Depends(get_db),
    service: MenuService = Depends(get_menu_service),
):
    """"Change for this store only": the chosen stores get their own copy and keep their item_id."""
    stores = [await resolve_active_store(db, s) for s in body.stores]
    return await service.split_definition(definition_id, stores, body.overrides)


# ------------------------------------------------------------------ store menu
@router.get("/stores/{store}/items", response_model=List[StoreItemOut])
async def list_store_items(
    category_id: Optional[str] = None,
    availability: Optional[int] = Query(None, ge=0, le=1),
    store: Store = Depends(path_store),
    service: MenuService = Depends(get_menu_service),
):
    return await service.list_store_items(store, category_id, availability)


@router.post("/stores/{store}/items", response_model=StoreItemOut, status_code=201)
async def add_item_to_store(body: AddToStoreRequest, store: Store = Depends(path_store),
                            service: MenuService = Depends(get_menu_service)):
    return await service.add_to_store(store, body.definition_id, body.availability)


@router.post("/stores/{store}/items/availability", response_model=BulkAvailabilityOut)
async def bulk_availability(body: BulkAvailabilityRequest, store: Store = Depends(path_store),
                            service: MenuService = Depends(get_menu_service)):
    return await service.bulk_availability(store, body.item_ids, body.availability)


@router.patch("/stores/{store}/items/{item_id}", response_model=StoreItemOut)
async def set_item_availability(item_id: str, body: AvailabilityRequest, store: Store = Depends(path_store),
                                service: MenuService = Depends(get_menu_service)):
    return await service.set_availability(store, item_id, body.availability)


@router.delete("/stores/{store}/items/{item_id}")
async def remove_item_from_store(item_id: str, store: Store = Depends(path_store),
                                 service: MenuService = Depends(get_menu_service)):
    return await service.remove_from_store(store, item_id)


@router.get("/stores/{store}/menu-document")
async def store_menu_document(
    include_unavailable: bool = False,
    store: Store = Depends(path_store),
    service: MenuService = Depends(get_menu_service),
) -> Dict[str, Any]:
    """The exact Petpooja-shaped document this store's kiosk catalog is built from."""
    return await service.menu_document(store, include_unavailable)


@router.get("/stores/{store}/menu-source", response_model=MenuSourceOut)
async def get_menu_source(store: Store = Depends(path_store)):
    """Where this store's kiosk menu comes from: "petpooja" (the stored Petpooja menus) or "temp" (in-house)."""
    return {"store_id": store.id, "store_code": store.store_code, "menu_source": store.menu_source}


@router.put("/stores/{store}/menu-source", response_model=MenuSourceOut)
async def set_menu_source(body: MenuSourceRequest, store: Store = Depends(path_store),
                          service: MenuService = Depends(get_menu_service)):
    """Cut a store over to the in-house menu ("temp") or back to Petpooja ("petpooja"). Clears its caches."""
    return await service.set_menu_source(store, body.menu_source)


# ------------------------------------------------------------------ shared categories / taxes / add-on groups
@router.get("/categories")
async def list_categories(service: MenuService = Depends(get_menu_service)) -> List[Dict[str, Any]]:
    return await service.list_categories()


@router.patch("/categories/{category_id}", response_model=SharedEditOut)
async def patch_category(category_id: str, changes: Dict[str, Any],
                         service: MenuService = Depends(get_menu_service)):
    """Rename, re-rank, change the image or active flag. Updates every item in the category."""
    return await service.patch_category(category_id, changes)


@router.get("/taxes")
async def list_taxes(service: MenuService = Depends(get_menu_service)) -> List[Dict[str, Any]]:
    return await service.list_taxes()


@router.patch("/taxes/{tax_id}", response_model=SharedEditOut)
async def patch_tax(tax_id: str, changes: Dict[str, Any], service: MenuService = Depends(get_menu_service)):
    """Change a tax (e.g. a GST rate). Updates every item carrying it."""
    return await service.patch_tax(tax_id, changes)


@router.get("/addon-groups")
async def list_addon_groups(service: MenuService = Depends(get_menu_service)) -> List[Dict[str, Any]]:
    return await service.list_addon_groups()


@router.patch("/addon-groups/{group_id}", response_model=SharedEditOut)
async def patch_addon_group(group_id: str, changes: Dict[str, Any],
                            service: MenuService = Depends(get_menu_service)):
    """Change an add-on group (name, rank, active, or its full addongroupitems list)."""
    return await service.patch_addon_group(group_id, changes)


# ------------------------------------------------------------------ import
@router.post("/import")
async def import_menu(
    body: ImportRequest,
    db: AsyncSession = Depends(get_db),
    service: MenuService = Depends(get_menu_service),
) -> Dict[str, Any]:
    """
    Seed a store from a Petpooja menu. ``dry_run`` (default) changes nothing. Startup migration
    0002 already seeds every store once with ``source = "menu_history"``; use this for anything later.

    The report's ``parity`` compares the rebuilt menu with the import source; ``current_kiosk``
    compares it with the menu row the kiosk serves today (newest petpooja or ktr-one row), i.e. what
    changes for customers at cutover.
    """
    store = await resolve_active_store(db, body.store)
    return await service.import_menu(store, body.source, body.menu, body.merge_across_stores, body.dry_run,
                                     menu_row_id=body.menu_row_id)
