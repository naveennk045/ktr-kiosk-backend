"""
Petpooja node templates. Every stored item document starts from ITEM_DEFAULTS, so it always has
the full Petpooja item shape (field names and string types as Petpooja sent them).
"""

from typing import Any, Dict, List

ITEM_DEFAULTS: Dict[str, Any] = {
    "itemname": "",
    "price": "0.00",
    "active": "1",
    "in_stock": "2",
    "item_categoryid": "",
    "item_tax": "",
    "item_attributeid": "1",
    "item_ordertype": "1,2,3",
    "itemrank": "1",
    "itemdescription": "",
    "item_image_url": "",
    "item_packingcharges": "0",
    "gst_type": "services",
    "tax_inclusive": False,
    "ignore_taxes": "0",
    "ignore_discounts": "0",
    "itemallowvariation": "0",
    "variation_groupname": "",
    "variation": [],
    "itemallowaddon": "0",
    "itemaddonbasedon": "0",
    "addon": [],
    "is_combo": "0",
    "is_recommend": "0",
    "item_favorite": "0",
    "markup_price": "",
    "sap_code": "",
    "item_tags": [],
    "cuisine": [],
    "item_info": {"spice_level": "not-applicable"},
    "minimumpreparationtime": "",
}

CATEGORY_DEFAULTS: Dict[str, Any] = {
    "categoryid": "",
    "categoryname": "",
    "categoryrank": "99",
    "active": "1",
    "category_image_url": "",
    "categorytimings": "",
    "parent_category_id": "0",
    "group_category_id": "",
    "tags": None,
}

TAX_DEFAULTS: Dict[str, Any] = {
    "taxid": "",
    "taxname": "",
    "tax": "0",
    "taxtype": "1",
    "tax_taxtype": "1",
    "tax_ordertype": "1,2,3",
    "tax_coreortotal": "2",
    "rank": "1",
    "active": "1",
    "description": "",
    "consider_in_core_amount": "0",
}

VARIATION_DEFAULTS: Dict[str, Any] = {
    "id": "",
    "variationid": "",
    "name": "",
    "groupname": "",
    "price": "0.00",
    "active": "1",
    "variationrank": "1",
    "item_packingcharges": "0",
    "addon": [],
    "variationallowaddon": "0",
}

ADDON_ITEM_DEFAULTS: Dict[str, Any] = {
    "addonitemid": "",
    "addonitem_name": "",
    "addonitem_price": "0",
    "addonitem_rank": "1",
    "active": "1",
    "attributes": "1",
    "sap_code": "",
}

# Static sections of the Petpooja menu document (unchanged since Petpooja).
ATTRIBUTES: List[Dict[str, str]] = [
    {"active": "1", "attribute": "veg", "attributeid": "1"},
    {"active": "1", "attribute": "non-veg", "attributeid": "2"},
    {"active": "1", "attribute": "egg", "attributeid": "3"},
]

ORDERTYPES: List[Dict[str, Any]] = [
    {"ordertype": "Delivery", "ordertypeid": 1},
    {"ordertype": "Pick Up", "ordertypeid": 2},
    {"ordertype": "Dine In", "ordertypeid": 3},
]
