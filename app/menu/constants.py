"""Constants for the temporary in-house menu (see docs/temp-menu-management.md)."""

import enum


class TempDataType(enum.IntEnum):
    """Purpose of a ``temp_data`` row. Add a constant for each new kind of temporary data."""

    ITEM_DATA = 1


# stores.menu_source: where a store's kiosk menu comes from.
MENU_SOURCE_PETPOOJA = "petpooja"
MENU_SOURCE_TEMP = "temp"
MENU_SOURCES = (MENU_SOURCE_PETPOOJA, MENU_SOURCE_TEMP)

# New kiosk item ids start far above Petpooja's (~1.3e9) so they never collide with imported ids.
TEMP_ITEM_ID_START = 5_000_000_000
# Ids for things embedded in item documents (new categories, taxes, add-on groups, variations).
TEMP_MENU_REF_START = 7_000_000_000

# menus.provider values the kiosk serves when a store is on Petpooja (newest row wins).
KIOSK_MENU_PROVIDERS = ("petpooja", "ktr-one")
LIVE_MENU_PROVIDER = "ktr-one"  # rows saved by ktr-one's LiveMenuPage (POST /itemdetails)
# The menus row LiveMenuPage offers every store to pick items from (see app/routers/itemdetails.py).
LIVE_MENU_MASTER_ROW_ID = 1
