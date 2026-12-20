-- Temporary in-house menu (replaces the Petpooja menu). See docs/temp-menu-management.md.
-- The app also creates these on startup (create_all + ALTER for stores.menu_source); this script
-- is the reviewed record and can be run by hand. Safe to run more than once.

BEGIN;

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
);
CREATE INDEX IF NOT EXISTS ix_temp_data_type_live ON temp_data (type) WHERE NOT is_deleted;

-- New kiosk item ids start far above Petpooja's (~1.3e9).
CREATE SEQUENCE IF NOT EXISTS temp_items_item_id_seq START WITH 5000000000;

-- Key is (store_id, item_id): Petpooja outlets can share item ids, and an item listed in
-- several stores keeps one id where it can.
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
);
CREATE INDEX IF NOT EXISTS ix_temp_items_store_live ON temp_items (store_id) WHERE NOT is_deleted;
CREATE INDEX IF NOT EXISTS ix_temp_items_temp_data_id ON temp_items (temp_data_id);

-- Ids for things embedded in item documents (new categories, taxes, add-on groups, variations).
CREATE SEQUENCE IF NOT EXISTS temp_menu_ref_seq START WITH 7000000000;

-- Where each store's kiosk menu comes from: 'petpooja' (default) or 'temp'.
ALTER TABLE stores ADD COLUMN IF NOT EXISTS menu_source VARCHAR(16) NOT NULL DEFAULT 'petpooja';

COMMIT;

-- Rollback (only once no store uses menu_source = 'temp'):
--   DROP TABLE temp_items; DROP TABLE temp_data;
--   DROP SEQUENCE temp_items_item_id_seq; DROP SEQUENCE temp_menu_ref_seq;
--   ALTER TABLE stores DROP COLUMN menu_source;
