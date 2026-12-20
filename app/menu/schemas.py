"""Request and response models for /admin/menu. Item ``data`` is the Petpooja item node (a dict)."""

from datetime import datetime
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

Availability = Literal[0, 1]


# ---------------------------------------------------------------- requests
class StoreListingIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    store: str = Field(..., description="Numeric store id or store_code, e.g. KTR-BANDRA")
    availability: Availability = 1


class ItemCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    data: Dict[str, Any]
    stores: List[StoreListingIn] = Field(..., min_length=1)


class ItemReplaceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: int = Field(..., ge=1, description="The version you loaded; 409 if someone changed it since")
    data: Dict[str, Any]


class ItemPatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: int = Field(..., ge=1)
    data: Dict[str, Any] = Field(..., min_length=1)


class SplitRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    stores: List[str] = Field(..., min_length=1, description="Stores that get their own copy")
    overrides: Dict[str, Any] = Field(default_factory=dict, description="Changes for the copy, e.g. a price")


class AddToStoreRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    definition_id: int
    availability: Availability = 1


class AvailabilityRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    availability: Availability


class BulkAvailabilityRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    item_ids: List[str] = Field(..., min_length=1, max_length=500)
    availability: Availability


class MenuSourceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    menu_source: Literal["petpooja", "temp"]


class ImportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    store: str
    source: Literal["menu_history", "latest_menu_row", "menu_row", "payload"] = Field(
        "latest_menu_row",
        description='"menu_history": what the kiosk serves today plus every older item the store has had '
                    '(unavailable); the startup seed uses this. "latest_menu_row": the store\'s newest Petpooja '
                    'push. "menu_row": the row in menu_row_id. "payload": the JSON in menu.',
    )
    menu_row_id: Optional[int] = Field(None, description='Row of the menus table when source is "menu_row"')
    menu: Optional[Dict[str, Any]] = Field(None, description='Full Petpooja menu JSON when source is "payload"')
    merge_across_stores: bool = True
    dry_run: bool = True


# ---------------------------------------------------------------- responses
class StoreListingOut(BaseModel):
    store_id: int
    store_code: str
    item_id: str
    availability: int


class DefinitionOut(BaseModel):
    definition_id: int
    version: int
    is_deleted: bool
    data: Dict[str, Any]
    stores: List[StoreListingOut]
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None
    created_by: Optional[int] = None
    updated_by: Optional[int] = None


class StoreItemOut(BaseModel):
    store_id: int
    store_code: str
    item_id: str
    definition_id: int
    availability: int
    live: bool = Field(..., description="Shown on the kiosk: available here and the item is active")
    version: int
    data: Dict[str, Any]
    updated_at: Optional[datetime] = None
    updated_by: Optional[int] = None


class BulkAvailabilityOut(BaseModel):
    updated: int
    not_found: List[str]


class SharedEditOut(BaseModel):
    id: str
    value: Dict[str, Any]
    items_updated: int


class MenuSourceOut(BaseModel):
    store_id: int
    store_code: str
    menu_source: str
