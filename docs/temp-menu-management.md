# Temporary in-house menu management (replaces Petpooja menu)

Status: backend live (merged 2026-12-20); startup migrations create the tables, seed every store and number the item order; dashboard Menu page in ktr-one-client (branch `menu-management`) · Lifetime: ~2 months, until proper menu management ships · Owner: kiosk-server

## 1. Goal and constraints

- We can no longer use Petpooja, so the menu (items, prices, taxes, variations, add-ons) has to live in our own DB.
- The solution is temporary, so it should be small: **one JSON document per item, holding everything about that item**, plus a per-store row for availability.
- **Backward compatibility is the main requirement.** Each item document is the Petpooja `items[]` node (see `items.json`) with every field kept. Kiosk, KDS, TMS, order pricing, tax and analytics must keep working without changes.
- Supported operations: create item, update item, toggle availability per store.

## 2. Decisions

| Topic | Decision |
|---|---|
| Storage | `temp_data` holds only `ITEM_DATA = 1`. Each item document embeds its category, its taxes and its add-on groups. There are no separate category or tax rows. |
| Petpooja order push | **Stopped.** `sync_order_to_kds` returns early for stores on the new menu. Orders stay `kds_status = NOT_POSTED` (shown as `erpStatus` in the dashboard). Nothing retries that status, and our own KDS and TMS don't depend on it. |
| Prices across stores | Admins edit prices. An edit applies to every store that lists the item. "Change for this store only" splits the item for that store (§7.2). |
| Unavailable items | Hidden on the kiosk, as today. No "sold out" display. |
| Permissions | Admin only: every `/admin/menu` route uses `require_admin`. No role split. |
| Images | **No image upload for now** (decided 2026-12-20). Seeded items keep their Petpooja `item_image_url` / `category_image_url`, and the existing `ITEM_IMAGES` / `CATEGORY_IMAGES` overrides and the store-2 rule in `catalog_service.py` still apply, because item and category ids are kept. New items have no image: the dashboard form doesn't offer one and `item_image_url` stays `""`. |
| Seeding | **One-time startup migration** (§8.1). The tables and the seed run once per database at startup, recorded in `app_migrations`. |

## 3. Core idea: rebuild the Petpooja menu document for each store

Today everything downstream reads one Petpooja-shaped menu document:

```
Petpooja push ──► menus.data (JSONB) ──► CatalogService ──► PetpoojaMapper.build() ──► Redis ──► GET /catalog  (kiosk)
                                                                                    └──► OrderService (price, tax, variations, add-ons)
```

The new tables replace only the **source** of that document:

```
temp_data + temp_items ──► MenuComposer.build(store) ──► (same) PetpoojaMapper.build() ──► Redis ──► GET /catalog
```

`MenuComposer` outputs `{ categories, items, taxes, addongroups, variations, attributes, ordertypes, restaurants }`, the same shape Petpooja pushed. `PetpoojaMapper`, `tax_utils`, `OrderService`, the KDS and the TMS stay untouched. The kiosk clients need **zero changes**.

## 4. Data model

### 4.1 Tables

- **`temp_data`** holds one row per item definition (`type = 1`). `data` is the full item document, with its category, taxes and add-on groups embedded. `version` stops two admins from overwriting each other's edits. Soft delete keeps old orders resolvable.
- **`temp_items`** holds one row per store that lists an item. `item_id` **is** the `itemid`/`skuCode` the kiosk and orders see. `availability` is per store. The name has a `temp_` prefix because the real menu management will want the name `items`.
  - **The key is `(store_id, item_id)`, not `item_id` alone.** Petpooja outlets can share item ids: in the local dev data, both stores' Petpooja menus use the same 36 item ids and the same category and tax ids. With `item_id` alone as the key, importing the second store would collide. It also lets an item listed in several stores keep one id everywhere, which keeps analytics simpler.
- **`stores.menu_source`** (`'petpooja'` or `'temp'`) lets us cut over one store at a time. Flipping it back rolls back instantly.

One definition can be listed in several stores, and each store gets its own `item_id` and `availability`. Editing the definition changes the item in every store listing it. If one store needs a different price, **split** the definition (§7.2). That store's row then points to a new definition and **keeps its `item_id`**, so nothing changes for the kiosk.

```mermaid
erDiagram
    stores ||--o{ temp_items : "lists"
    temp_data ||--o{ temp_items : "item definition"
    admin_users ||--o{ temp_data : "created_by / updated_by"
    admin_users ||--o{ temp_items : "created_by / updated_by"

    temp_data {
        bigint id PK "definition_id"
        smallint type "1 = ITEM_DATA"
        jsonb data "Petpooja item node + category + taxes + addongroups"
        int version
        bool is_deleted
        timestamptz created_at
        timestamptz updated_at
        int created_by FK
        int updated_by FK
    }
    temp_items {
        int store_id PK,FK
        bigint item_id PK "= itemid / skuCode"
        bigint temp_data_id FK
        smallint availability "0 or 1"
        bool is_deleted
        timestamptz created_at
        timestamptz updated_at
        int created_by FK
        int updated_by FK
    }
```

### 4.2 DDL (startup migration `0001_temp_menu_schema`)

The statements live in `app/menu/migrations.py` (`SCHEMA_STATEMENTS`), which is the only place they're defined: `temp_data` and `temp_items` are left out of `create_all` in `app/main.py`, and the models' sequences aren't attached to `Base.metadata`. Keep the models in `app/db/models/temp_menu.py` in step with them. The migration runs once per database at startup (§8.1).

```sql
CREATE TABLE IF NOT EXISTS temp_data (
    id          BIGSERIAL PRIMARY KEY,
    type        SMALLINT    NOT NULL,              -- TempDataType: 1 = ITEM_DATA (more purposes can be added later)
    data        JSONB       NOT NULL,
    version     INTEGER     NOT NULL DEFAULT 1,
    is_deleted  BOOLEAN     NOT NULL DEFAULT FALSE,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    created_by  INTEGER REFERENCES admin_users(id),
    updated_by  INTEGER REFERENCES admin_users(id)
);
CREATE INDEX IF NOT EXISTS ix_temp_data_type_live ON temp_data (type) WHERE NOT is_deleted;

-- New items get ids far above Petpooja's (~1.3e9) so they never collide with imported ids.
CREATE SEQUENCE IF NOT EXISTS temp_items_item_id_seq START WITH 5000000000;

CREATE TABLE IF NOT EXISTS temp_items (
    store_id      INTEGER     NOT NULL REFERENCES stores(id) ON DELETE CASCADE,
    item_id       BIGINT      NOT NULL,     -- server assigns: Petpooja itemid on import, else nextval('temp_items_item_id_seq')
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
);
CREATE INDEX IF NOT EXISTS ix_temp_items_store_live ON temp_items (store_id) WHERE NOT is_deleted;
CREATE INDEX IF NOT EXISTS ix_temp_items_temp_data_id ON temp_items (temp_data_id);

-- Ids for things embedded in item documents: new categories, taxes, add-on groups,
-- add-on items and variations.
CREATE SEQUENCE IF NOT EXISTS temp_menu_ref_seq START WITH 7000000000;

ALTER TABLE stores ADD COLUMN IF NOT EXISTS menu_source VARCHAR(16) NOT NULL DEFAULT 'petpooja';
```

Rollback, only once no store uses `menu_source = 'temp'`: `DROP TABLE temp_items; DROP TABLE temp_data; DROP SEQUENCE temp_items_item_id_seq; DROP SEQUENCE temp_menu_ref_seq; ALTER TABLE stores DROP COLUMN menu_source; DELETE FROM app_migrations WHERE name LIKE '000%_temp_menu_%';`

`type` has no CHECK constraint on purpose: a new purpose only needs a new constant in `TempDataType`. There's no GIN index on `data`, because there are only tens of rows and every read loads the whole set.

### 4.3 ID rules (important)

| Thing | ID seen by kiosk / orders | Where it comes from |
|---|---|---|
| Item | `itemid` = `skuCode` = **`temp_items.item_id`** (unique per store) | Import: Petpooja `itemid` (e.g. `1301947639`). New items: one value from `temp_items_item_id_seq` (5,000,000,000+), used in every store the item is created in. Listing an existing item in another store reuses its id where that store doesn't already use it. |
| Category | `category.categoryid` (and `item_categoryid`) | Import: Petpooja id kept (`9534538`, …). New: `temp_menu_ref_seq`. The Petpooja ids must survive: `order_service.py` hard-codes `9593393`, `9534540`, `9593400` for takeaway and KDS/TMS rules, and `CATEGORY_IMAGES` is keyed by these ids. |
| Tax | `taxes[].taxid` (and `item_tax`) | Import: Petpooja id kept (`459996` CGST, `459997` SGST). New: `temp_menu_ref_seq`. |
| Add-on group / add-on item | `addongroups[].addongroupid` / `addonitemid` | Import: Petpooja id kept. New: `temp_menu_ref_seq`. |
| Variation | `variation[].id` | Kept when the client sends it back, otherwise assigned from `temp_menu_ref_seq`. Must stay stable: `order_items.variation_id` stores it. |

**The server owns these ids.** The client never sets `itemid`. New categories, taxes, groups and variations arrive without an id, and the server assigns one.

### 4.4 The item document (`temp_data.data`)

The document holds the Petpooja item node with every field kept, unknown ones included (`extra="allow"`). Missing keys are filled from a defaults template taken from `items.json`. Three embedded sections are added: `category`, `taxes` and `addongroups`.

```json
{
  "itemname": "Benne Garlic Roast Masala Dose",
  "price": "200.00",
  "active": "1",
  "in_stock": "1",
  "item_categoryid": "9534538",
  "item_tax": "459996,459997",
  "item_attributeid": "1",
  "item_ordertype": "1,2,3",
  "itemrank": "1",
  "itemdescription": "",
  "item_image_url": "https://…/MAK08531.jpg",
  "item_packingcharges": "0",
  "gst_type": "services",
  "tax_inclusive": false,
  "ignore_taxes": "0",
  "ignore_discounts": "0",
  "itemallowvariation": "0",
  "variation_groupname": "",
  "variation": [],
  "itemallowaddon": "0",
  "itemaddonbasedon": "0",
  "addon": [],
  "is_combo": "0", "is_recommend": "0", "item_favorite": "0",
  "markup_price": "", "sap_code": "", "item_tags": [], "cuisine": [],
  "item_info": { "spice_level": "not-applicable" },
  "minimumpreparationtime": "",

  "category": {
    "categoryid": "9534538", "categoryname": "Bengaluru Dose", "categoryrank": "3", "active": "1",
    "category_image_url": "https://…/MAK08114.jpg", "categorytimings": "",
    "parent_category_id": "0", "group_category_id": "", "tags": null
  },
  "taxes": [
    { "taxid": "459996", "taxname": "CGST", "tax": "2.5", "taxtype": "1", "tax_taxtype": "1", "tax_ordertype": "1,2,3",
      "tax_coreortotal": "2", "rank": "1", "active": "1", "description": "", "consider_in_core_amount": "0" },
    { "taxid": "459997", "taxname": "SGST", "tax": "2.5", "taxtype": "1", "tax_taxtype": "1", "tax_ordertype": "1,2,3",
      "tax_coreortotal": "2", "rank": "2", "active": "1", "description": "", "consider_in_core_amount": "0" }
  ],
  "addongroups": []
}
```

A variation entry (only used when `itemallowvariation = "1"`, and then `price` is `"0"`, as in Petpooja):

```json
{ "id": "7000000001", "variationid": "7000000001", "name": "Large", "groupname": "Size",
  "price": "120.00", "active": "1", "variationrank": "1", "item_packingcharges": "0",
  "addon": [], "variationallowaddon": "0" }
```

An embedded add-on group, with the item's reference to it in `addon[]`:

```json
"addon": [ { "addon_group_id": "7000000005", "addon_item_selection_min": "0", "addon_item_selection_max": "2" } ],
"addongroups": [ { "addongroupid": "7000000005", "addongroup_name": "Extras", "addongroup_rank": "1", "active": "1",
                   "addongroupitems": [ { "addonitemid": "7000000006", "addonitem_name": "Extra Benne",
                                          "addonitem_price": "30.00", "addonitem_rank": "1", "active": "1", "attributes": "1" } ] } ]
```

Values are stored the Petpooja way: numbers as strings (`"200.00"`) and flags as `"0"`/`"1"`. The API also accepts real numbers and booleans and converts them before saving.

### 4.5 Keeping the embedded copies consistent

The same category, tax or add-on group is copied into many items. These rules keep the copies identical:

1. **The id is the key.** All live items carrying category `9534538` hold the same `category` object. The same holds for taxes and add-on groups.
2. **An item save only chooses.** It picks an existing category, taxes and groups by id, or creates new ones without an id. For an existing id, the server **overwrites** the embedded object with the stored copy. Editing one item therefore can never rename a category by accident.
3. **The server keeps the old fields in step.** `item_categoryid` always equals `category.categoryid`, and `item_tax` always equals the `taxid`s of `taxes` joined by commas. Old readers that only look at the Petpooja fields stay correct.
4. **Editing a shared object goes through its own call.** That call updates every item carrying the id in one statement and one transaction (§7.1). It also bumps each item's `version`, so an admin editing a stale copy of one of those items gets a 409.

```sql
-- PATCH /admin/menu/categories/9534538  { "categoryname": "Bengaluru Benne Dose", "categoryrank": "2" }
UPDATE temp_data
SET    data = jsonb_set(data, '{category}', (data->'category') || CAST(:changes AS jsonb)),
       version = version + 1, updated_at = now(), updated_by = :admin_id
WHERE  type = 1 AND NOT is_deleted AND data->'category'->>'categoryid' = :category_id;
```

A category or tax exists only while some item uses it. That's fine: the kiosk shows only categories that have items anyway.

## 5. Building the kiosk menu (`app/menu/composer.py`)

```python
async def build_menu_document(db, store, include_unavailable=False) -> dict:
    rows = SELECT ti.item_id, ti.availability, td.data
           FROM temp_items ti JOIN temp_data td ON td.id = ti.temp_data_id
           WHERE ti.store_id = :store AND NOT ti.is_deleted AND NOT td.is_deleted AND td.type = 1
           ORDER BY (td.data->>'itemrank')::int, td.id      -- import inserts in original order → same kiosk order as today

    items, categories, taxes, addongroups = [], {}, {}, {}
    for r in rows:
        live = r.data.get("active") == "1" and r.availability == 1
        if not live and not include_unavailable:
            continue
        doc = dict(r.data)
        cat, txs, ags = doc.pop("category"), doc.pop("taxes", []), doc.pop("addongroups", [])
        categories.setdefault(cat["categoryid"], cat)          # once per id; copies are identical (§4.5)
        for t in txs:  taxes.setdefault(t["taxid"], t)
        for g in ags:  addongroups.setdefault(g["addongroupid"], g)
        items.append({**doc, "itemid": str(r.item_id), "active": "1" if live else "0"})

    return {
        "success": "1",
        "categories": list(categories.values()), "items": items,
        "taxes": list(taxes.values()), "addongroups": list(addongroups.values()),
        "variations": [], "discounts": [], "tables": [],
        "attributes": [{"attributeid": "1", "attribute": "veg", "active": "1"}, …],
        "ordertypes": [{"ordertypeid": 1, "ordertype": "Delivery"}, {"ordertypeid": 2, "ordertype": "Pick Up"}, {"ordertypeid": 3, "ordertype": "Dine In"}],
        "restaurants": [{"restaurantid": str(store.id), "active": "1", "details": {"restaurantname": store.store_name, …}}],
    }
```

- **Store availability** drives the Petpooja `active` flag, and the mapper already hides inactive items. So an unavailable item disappears from the kiosk, the same as when it was switched off in Petpooja. `in_stock` is passed through unchanged.
- A store only gets the categories, taxes and add-on groups that its own items use.
- **Caching:** this reuses the existing Redis keys `petpooja_catalog_data_{store_id}_{channel}`. Every write deletes the keys of the affected stores **after** the DB commit:
  - toggle: that store
  - item edit: every store listing the definition
  - category or tax edit: every store with `menu_source = 'temp'`

  If Redis is down, each request rebuilds from Postgres with one query, which is fine.

## 6. Changes to existing code to drop Petpooja

| File | Change |
|---|---|
| `app/services/catalog_service.py` | In `get_catalog()`: if `store.menu_source == 'temp'`, a cache miss goes to `MenuComposer` → `process_and_cache_menu(doc, channel)`. Never fall through to the `menus` table or the Petpooja live API for these stores. |
| `app/core/dependencies.py` | `get_catalog_service` and `get_order_service` stop raising 503 when a store has no Petpooja credentials, as long as `menu_source == 'temp'`. Make the Petpooja client optional. |
| `app/services/order_service.py` | **Stop the Petpooja order push:** `sync_order_to_kds()` returns early for temp stores and logs `petpooja.sync_skipped`. `kds_status` stays `NOT_POSTED`. Its 5 call sites in `payment_service.py` stay as they are. |
| `app/services/payment_service.py` | Building the order service from an order no longer needs Petpooja credentials for temp stores. |
| `app/routers/petpooja.py` | Menu webhook: if the store is `temp`, store the row for reference but don't rebuild the cache, so a stray push can't overwrite the live menu. |
| `app/routers/itemdetails.py` | Compatibility layer so the existing **ktr-one LiveMenuPage keeps working unchanged**. `GET` returns `build_menu_document(store, include_unavailable=True)`. `POST {items, categories}` sets `availability = 1` for the posted `itemid`s and `0` for the store's other items, which turns it into a bulk toggle. Remove it once the new dashboard screens ship. |
| `app/main.py` | Mount `app/menu/router.py`. Leave `temp_data` / `temp_items` out of `create_all`, then run the startup migrations (`app/db/migrations.py`, §8.1) before anything reads `stores`. |

## 7. API design

All routes are under `/admin/menu` and are **admin only** (`require_admin`, Bearer token from `POST /auth/login`). `{store}` accepts a numeric id or a `store_code` (`KTR-BANDRA`), through the existing `resolve_active_store`. The audit columns are filled from the session user. The kiosk contract **does not change**: `GET /catalog/?channel=…` with `X-Store-Id`.

### 7.1 Endpoint map

| Method | Path | Purpose |
|---|---|---|
| **Items (definitions)** |||
| GET | `/admin/menu/items?store=&category_id=&q=&include_deleted=false` | List definitions, each with the stores it's listed in |
| POST | `/admin/menu/items` | Create a definition and list it in one or more stores |
| GET | `/admin/menu/items/{definition_id}` | Get one definition |
| PUT | `/admin/menu/items/{definition_id}` | Replace the whole document (needs `version`) |
| PATCH | `/admin/menu/items/{definition_id}` | Merge top-level keys, e.g. a price change (needs `version`). Applies to all stores listing it. |
| DELETE | `/admin/menu/items/{definition_id}` | Soft-delete the definition and all its store rows |
| POST | `/admin/menu/items/{definition_id}/split` | "Change for this store only": give some stores their own copy with overrides |
| **Store menu (availability)** |||
| GET | `/admin/menu/stores/{store}/items?category_id=&availability=` | One store's items with availability |
| POST | `/admin/menu/stores/{store}/items` | List an existing definition in this store (or restore a removed one) |
| PATCH | `/admin/menu/stores/{store}/items/{item_id}` | **Toggle availability** `{ "availability": 0 }` |
| POST | `/admin/menu/stores/{store}/items/availability` | Bulk toggle `{ "item_ids": [...], "availability": 0 }` |
| DELETE | `/admin/menu/stores/{store}/items/{item_id}` | Remove the item from this store (soft) |
| GET | `/admin/menu/stores/{store}/menu-document?include_unavailable=false` | The exact Petpooja-shaped document the kiosk catalog is built from (QA, diffing) |
| GET | `/admin/menu/stores/{store}/menu-source` | Which menu the store's kiosk uses now: `petpooja` or `temp`. The dashboard's Menu page reads it. |
| PUT | `/admin/menu/stores/{store}/menu-source` | **Cutover / rollback** `{ "menu_source": "temp" }` or `"petpooja"`. Clears the store's caches. Refuses `temp` (409) while the store has no items. |
| **Lookups and shared edits** (no tables behind them; read from and written to the item documents) |||
| GET | `/admin/menu/categories` | Distinct categories across live items, with item counts. Feeds the item form dropdown. |
| PATCH | `/admin/menu/categories/{categoryid}` | Rename, re-rank, change image or active. Updates every item carrying it (§4.5). |
| GET | `/admin/menu/taxes` | Distinct taxes across live items. Feeds the item form pick list. |
| PATCH | `/admin/menu/taxes/{taxid}` | Change a tax (e.g. a GST rate change). Updates every item carrying it. |
| GET | `/admin/menu/addon-groups` | Distinct add-on groups across live items. |
| PATCH | `/admin/menu/addon-groups/{addongroupid}` | Change a group's name, rank, active flag, or its whole `addongroupitems` list (add-on item ids are kept). Updates every item carrying it. |
| **Import** |||
| POST | `/admin/menu/import` | Seed a store (`dry_run` supported). `source`: `menu_history` (what the startup seed uses, §8.1), `latest_menu_row` (newest Petpooja push), `menu_row` (a given `menus` row) or `payload` (pasted JSON). The startup migration already seeds every store once; use this for anything later. |

Add-on groups work in the document and the composer, the import keeps them, and they can be listed and edited. Items can attach existing groups by `addon_group_id`. **Creating a new add-on group isn't supported yet** (422 with a clear message). The local dev data has one group ("Extras": Neer Chutney on Medu Wada, Dal Vada, Idli Chutney and Thatte Idli), so imports carry it over.

### 7.2 Examples

**Create an item in an existing category, and list it in both stores**

```http
POST /admin/menu/items
{
  "data": {
    "itemname": "Ghee Podi Thatte Idli",
    "price": "160.00",
    "item_categoryid": "9534536",
    "item_tax": "459996,459997",
    "item_attributeid": "1",
    "item_ordertype": "1,2,3",
    "itemdescription": "",
    "item_image_url": ""
  },
  "stores": [
    { "store": "KTR-BANDRA",  "availability": 1 },
    { "store": "KTR-VERSOVA", "availability": 0 }
  ]
}
```

The server fills `category` and `taxes` from the stored copies of `9534536` and `459996,459997`.

```http
201 Created
{
  "definition_id": 31,
  "version": 1,
  "data": { "itemname": "Ghee Podi Thatte Idli", "price": "160.00", "category": { "categoryid": "9534536", "categoryname": "Idli", "…": "…" },
            "taxes": [ { "taxid": "459996", "…": "…" }, { "taxid": "459997", "…": "…" } ], "…": "full node, defaults filled" },
  "stores": [
    { "store_id": 1, "store_code": "KTR-BANDRA",  "item_id": "5000000001", "availability": 1 },
    { "store_id": 2, "store_code": "KTR-VERSOVA", "item_id": "5000000002", "availability": 0 }
  ],
  "created_at": "2026-12-20T10:15:00+05:30", "updated_at": "…", "updated_by": "naveen"
}
```

**Create an item in a new category.** Send `category` without `categoryid`, and the server assigns one:

```http
POST /admin/menu/items
{ "data": { "itemname": "Mango Kesari Bath", "price": "120.00",
            "category": { "categoryname": "Desserts", "categoryrank": "6" },
            "item_tax": "459996,459997" },
  "stores": [ { "store": "KTR-BANDRA", "availability": 1 } ] }
```

If a live category already has that name, the server answers **409** with its id, so we don't end up with two "Desserts" tabs.

**Change the price** (applies to every store listing the item)

```http
PATCH /admin/menu/items/31
{ "version": 1, "data": { "price": "170.00" } }

200 OK  → same shape, "version": 2
409 Conflict  → { "detail": "This item was changed by someone else. Reload and try again.", "current_version": 2 }
```

**Change the price for one store only** (split). The store keeps its `item_id`, so the kiosk and orders see no difference:

```http
POST /admin/menu/items/31/split
{ "stores": ["KTR-VERSOVA"], "overrides": { "price": "180.00" } }

201 Created → the new definition, with Versova's existing item_id now pointing to it
```

**Toggle availability in one store** (the most frequent action: the kitchen ran out)

```http
PATCH /admin/menu/stores/KTR-BANDRA/items/1301947639
{ "availability": 0 }

200 OK → { "item_id": "1301947639", "store_id": 1, "availability": 0, "updated_at": "…" }
```

**Bulk toggle**

```http
POST /admin/menu/stores/KTR-BANDRA/items/availability
{ "item_ids": ["1301947633", "1301947634", "1301947636"], "availability": 0 }

200 OK → { "updated": 3, "not_found": [] }
```

**Rename a category** (updates every item in it)

```http
PATCH /admin/menu/categories/9534538
{ "categoryname": "Bengaluru Benne Dose" }

200 OK → { "id": "9534538", "value": { "categoryid": "9534538", "categoryname": "Bengaluru Benne Dose", "…": "…" }, "items_updated": 9 }
```

**Import (dry run first)**

```http
POST /admin/menu/import
{ "store": "KTR-BANDRA", "source": "payload", "menu": { "…": "the Petpooja export, e.g. items.json" }, "dry_run": true }

200 OK
{ "store_code": "KTR-BANDRA", "dry_run": true, "source": { "type": "payload" },
  "items": { "created": 23, "linked_to_existing": 0, "skipped_existing": 0, "skipped_invalid": 0 },
  "categories": { "reused": 0, "merged_by_name": 0, "kept": 6 },
  "taxes": { "reused": 0, "merged": 0, "kept": 2 },
  "addon_groups": { "reused": 0, "kept": 0 },
  "warnings": [],
  "parity": { "identical": true, "differences": [] },
  "current_kiosk": { "menu_row_id": 10, "provider": "ktr-one", "identical": false,
                     "differences": [ "item 1302832746 (Coasters) missing", "…" ] } }
```

`source` can be:
- `"latest_menu_row"`: the store's newest Petpooja push (`menus.provider = 'petpooja'`)
- `"menu_row"` with `"menu_row_id"`: any stored row of that store
- `"payload"` with `"menu"`: a full Petpooja JSON

The report has two comparisons:
- **`parity`** compares the rebuilt menu with the import source.
- **`current_kiosk`** compares it with the row the kiosk serves **today**: the newest `petpooja` **or** `ktr-one` row, the same rule as `CatalogService`. LiveMenuPage writes `ktr-one` rows that hold only the selected items. In the local dev data those rows also carry no taxes. So the latest Petpooja push is not necessarily what customers see. Read `current_kiosk` before cutting over: every difference listed there changes on the kiosk.

### 7.3 Errors

| Code | When |
|---|---|
| 400 | Unknown or inactive store, malformed body |
| 401 | Not signed in or not an admin (`require_admin`) |
| 404 | Definition, store item, category or tax not found |
| 409 | `version` mismatch. A new category uses the name of an existing live category. |
| 422 | Validation failed (§7.4). The body lists each failing field, e.g. `{"loc": ["data", "item_categoryid"], "msg": "category 123 does not exist"}` |

### 7.4 Validation (Pydantic models in `app/menu/schemas.py`)

- `itemname` is required, 1–200 characters, trimmed.
- `price` is a decimal ≥ 0, stored as `"0.00"`. When `itemallowvariation = "1"`: `price` is forced to `"0"`, and at least one active variation is needed, each with a name and a price ≥ 0.
- **Category:** either `item_categoryid` names a category already used by a live item, or `category` without an id comes with a non-empty `categoryname` (a new category).
- **Taxes:** every id in `item_tax` must be a tax already used by a live item. A new tax can only be added by sending it in `taxes` without a `taxid`, with `taxname` and `tax` between 0 and 100. Tax rates are never typed freely for an existing tax.
- **Add-ons:** every `addon[].addon_group_id` must exist, or be sent as a new group in `addongroups`. `min ≤ max`.
- `item_attributeid` must be one of `1` (veg), `2` (non-veg) or `3` (egg). `item_ordertype` must be a subset of `1,2,3`.
- `item_packingcharges` is a decimal ≥ 0. `gst_type` is `goods` or `services`.
- `itemallowvariation` and `itemallowaddon` are set by the server from whether `variation` / `addon` are empty.
- Unknown keys are kept (`extra="allow"`), so nothing the old JSON carried is lost.
- Responses give `created_by` / `updated_by` as `admin_users.id`.

## 8. Seeding, import and cutover

### 8.1 Startup migrations (one time)

`app/db/migrations.py` runs a list of one-time migrations at startup, in order, each once per database. Each is recorded in `app_migrations(name, applied_at, details)`. Production runs 2 gunicorn workers, and both start the app at once. A Postgres advisory lock (`pg_advisory_xact_lock`) lets one worker run a migration while the other waits, then finds it recorded and skips it. A migration and its record share one transaction, so a failure leaves nothing behind, and the migration runs again at the next startup. A `required` migration that fails stops startup. Any other failure is logged (`migration.failed`) and the app starts anyway.

| Migration | What it does |
|---|---|
| `0001_temp_menu_schema` (required) | Creates the tables, sequences and `stores.menu_source` (§4.2). |
| `0002_temp_menu_seed` | Seeds every store from its stored menus with `source = "menu_history"` (below), in one transaction. **Stores stay on Petpooja**: cutover is still the per-store switch below. Skips a store that's already on `temp`, or that has no stored menu. |
| `0003_temp_menu_item_order` | Numbers every item's `itemrank` 1..n in the order the kiosk lists them now (`renumbered_item_ranks()` in `document.py`). Petpooja gives every item `itemrank` 1, so the order otherwise rests on definition ids, and an item changed for one store only (a split: new definition, higher id) would move to the end. Every store's order stays exactly the same. |

**What `menu_history` seeds** (`merge_menu_history()` in `app/menu/import_plan.py`):
- The store's rows in `menus` (`petpooja` and `ktr-one`), newest first. A store that has used LiveMenuPage also gets the LiveMenuPage master row (`menus.id = 1`, which `/itemdetails` offers every store) at the end.
- The newest row is what the kiosk serves today. Its items are seeded as they are, with their availability, **so the kiosk is unchanged**.
- Every item found only in older rows is added **unavailable**, taken from the newest row that has it, so admins can switch it back on instead of re-creating it. Its category, taxes and add-on groups come from that same row when today's menu lacks them.
- Then the normal import runs (below), with `merge_across_stores` on.

The seed's report per store is stored in `app_migrations.details` and logged as `menu.seeded`. Each store's entry has:
- the menu rows read
- the item counts and availability counts
- `kiosk_unchanged`, which should be `true`, plus the first differences if it isn't

To run a migration again, delete its row from `app_migrations` and restart. The seed is idempotent: items a store already has are skipped.

**Item order after 0003:** items sort by `itemrank`, then definition id. A new item from the dashboard gets the next number after the last item in its category. The import API (§8.2) keeps Petpooja's `itemrank` (usually 1), so items imported later sort before numbered ones: set their display order afterwards.

**Checked against the production export** (`menus` rows 400–432, plus a stand-in for row 1, loaded into a copy of the dev database, with two app processes started at once):
- Bandra: 23 available and 23 older items unavailable, from 29 rows.
- Versova: 23 available and 21 unavailable, from 6 rows. All 44 matched Bandra's documents, so both stores share the definitions.
- `kiosk_unchanged` was `true` for both.
- Only one process ran the migrations.
- A restart ran nothing again.
- A forced rerun added nothing.
- After cutover, Bandra's kiosk catalog matched row 431 exactly, images included. An older item switched back on showed with its image and category.

### 8.2 Import algorithm

The import is idempotent and runs in one transaction. Process the Petpooja JSON's items in their original order. For each item:

1. **Embed** its category (looked up from `categories[]` by `item_categoryid`), its taxes (from `taxes[]` by the ids in `item_tax`) and its add-on groups (from `addongroups[]` by `addon[]`). Keep the Petpooja ids.
2. **Merge categories by name across stores.** If a live item already carries a category with the same normalised name and a different id, use the existing category instead. Taxes merge the same way, by name and rate. Without this, a new item listed in both stores would make Versova show two "Idli" tabs.
   - Note: if Versova's Petpooja category ids differ from Bandra's, merging moves Versova's items onto Bandra's ids. The hard-coded takeaway and KDS/TMS rules would then start applying to Versova's Extras and Coffee too. The dry-run report lists every merge, so check it.
3. If a `temp_items` row with this `itemid` already exists, **skip** the item. With `merge_across_stores`, **link** to an existing definition when name, price, category, taxes and variations all match. Otherwise **create** a definition.
4. Insert `temp_items(item_id = petpooja itemid, store, availability = 1 if active == "1" else 0)`.

### 8.3 Cutover checklist (per store)

1. Check the store's entry in `app_migrations.details` for `0002_temp_menu_seed`: `kiosk_unchanged` should be `true`. Compare `GET /admin/menu/stores/{store}/menu-document` with what the kiosk shows if in doubt.
   - `kiosk_unchanged` / `parity` is the main acceptance test: `PetpoojaMapper(today's row).build()` must equal `PetpoojaMapper(build_menu_document(store)).build()`. Same items, prices, taxes, categories and order.
   - A store seeded after another reuses categories that already exist under the same id, and the stored copy wins. So a store whose row names a category differently (e.g. "Wada / Snacks" vs "Vada / Snacks") would show that difference. Production's two stores have identical live rows, so they don't.
   - For a store added later, run `POST /admin/menu/import` as a dry run first (the default), then with `"dry_run": false`.
2. `PUT /admin/menu/stores/KTR-BANDRA/menu-source { "menu_source": "temp" }`. It clears the store's caches. From then on, this store's orders are no longer pushed to Petpooja.
3. Place a test order on the kiosk (dine-in and takeaway). Check the totals, the KOT, the KDS and the TMS board.
4. **Rollback:** `PUT …/menu-source { "menu_source": "petpooja" }`. The `menus` table is untouched, so the store serves its old rows again.

## 9. Implementation status

Built and tested (backend):

| Part | Files |
|---|---|
| Schema and seed | Startup migrations: runner `app/db/migrations.py`, menu migrations `app/menu/migrations.py`, wired in `app/main.py`. Models: `app/db/models/temp_menu.py`, `stores.menu_source` in `app/db/models/store.py`. |
| Document rules (validation, defaults, embedding, PATCH merge, shared edits, compose) | `app/menu/document.py`, `app/menu/defaults.py`, `app/menu/errors.py`, `app/menu/constants.py` |
| Import plan, history merge, parity check | `app/menu/import_plan.py`, `app/menu/parity.py` |
| Service, composer, cache | `app/menu/service.py`, `app/menu/composer.py`, `app/menu/cache.py` |
| API | `app/menu/router.py`, `app/menu/schemas.py`, `/itemdetails` compatibility in `app/routers/itemdetails.py` |
| Petpooja decoupling | `app/services/catalog_service.py`, `app/core/dependencies.py`, `app/services/order_service.py`, `app/services/payment_service.py`, `app/routers/petpooja.py` |
| Tests | `tests/menu/` (42 tests, no database needed): `.venv/bin/python -m unittest discover -s tests -t .` |

It was checked end to end against a copy of the local dev database, with the app running. Covered:
- import (dry run, real, idempotent re-import, second store with add-ons)
- cutover, and the kiosk catalog matching the Petpooja export exactly (image overrides included)
- toggles and bulk toggles, which reach the kiosk at once
- create with a new category, PATCH with version conflicts, split, category rename
- an order priced from the in-house menu, paid in cash, with the Petpooja push skipped (`NOT_POSTED`)
- an unavailable item being refused at order time
- the `/itemdetails` bulk toggle
- a stray Petpooja push being ignored
- delete and rollback
- the startup migrations and seed against the production menu export (§8.1)

Dashboard (ktr-one-client, Menu page at `/menu`, which replaces Live Menu):
- Which menu the store's kiosk shows (`GET`/`PUT …/menu-source`), with the switch both ways.
- Items grouped by category with on/off per item and per category, search and an on/off filter.
- Add and edit items (name, description, category or a new one, veg/non-veg/egg, price or sizes, taxes, add-on groups, display order). A shared item can be changed for every store or for this store only (split). Remove from this store, or delete an item only this store has. No image field (§2).
- Rename and reorder categories.
- A save over someone else's change is refused (409) and the list reloads.

Still to do:
- Creating new add-on groups (§7.1).
- `/itemdetails` (the compatibility layer for the old LiveMenuPage) can go once no dashboard build uses LiveMenuPage.

**Optional, if you want a change history:** add a `temp_data_history(temp_data_id, version, data, changed_by, changed_at)` table, written in the same transaction as every update. About 20 lines of code, and it gives undo and "who changed the price".

## 10. Still open

- **Image upload** for new items: not planned for now (§2). If it comes back, an item form field for `item_image_url` (and a place to store the files) is all the backend needs.
- **The production export didn't include `menus.id = 1`** (the LiveMenuPage master row). The seed reads it from the production database, so items found only there are seeded too, as unavailable.

## 11. Exit path to proper menu management

`item_id` stays stable and every document is Petpooja-shaped with its category and taxes inside. Moving to the real menu tables is then a one-off ETL from `temp_data` and `temp_items`, keeping `item_id`, so order history stays linked. Afterwards, drop `temp_items`, the `type = 1` rows of `temp_data`, the composer and the `menu_source` flag.
