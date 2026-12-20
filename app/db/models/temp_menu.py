"""
Temporary menu storage (document style), until proper menu management ships.

- ``temp_data``: one row per item definition (``type = TempDataType.ITEM_DATA``). ``data`` is the
  Petpooja item node with its category, taxes and add-on groups embedded.
- ``temp_items``: one row per store listing a definition. ``item_id`` is the ``itemid`` / ``skuCode``
  the kiosk and orders see. The key is (store_id, item_id) because Petpooja outlets can share item ids.
"""

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Sequence,
    SmallInteger,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB

from app.db.session import Base
from app.menu.constants import TEMP_ITEM_ID_START, TEMP_MENU_REF_START

# Not attached to Base.metadata: the tables and sequences are created by startup migration
# 0001_temp_menu_schema (app/menu/migrations.py), not by create_all.
TEMP_ITEM_ID_SEQ = Sequence("temp_items_item_id_seq", start=TEMP_ITEM_ID_START)
TEMP_MENU_REF_SEQ = Sequence("temp_menu_ref_seq", start=TEMP_MENU_REF_START)


class TempData(Base):
    __tablename__ = "temp_data"
    __table_args__ = (
        Index("ix_temp_data_type_live", "type", postgresql_where=text("NOT is_deleted")),
    )

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    type = Column(SmallInteger, nullable=False)
    data = Column(JSONB, nullable=False)
    version = Column(Integer, nullable=False, server_default=text("1"))
    is_deleted = Column(Boolean, nullable=False, server_default=text("false"))
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    created_by = Column(Integer, ForeignKey("admin_users.id"), nullable=True)
    updated_by = Column(Integer, ForeignKey("admin_users.id"), nullable=True)

    def __repr__(self):
        return f"<TempData(id={self.id}, type={self.type}, version={self.version})>"


class TempItem(Base):
    __tablename__ = "temp_items"
    __table_args__ = (
        UniqueConstraint("store_id", "temp_data_id", name="uq_temp_items_store_definition"),
        CheckConstraint("availability IN (0, 1)", name="ck_temp_items_availability"),
        Index("ix_temp_items_store_live", "store_id", postgresql_where=text("NOT is_deleted")),
    )

    store_id = Column(Integer, ForeignKey("stores.id", ondelete="CASCADE"), primary_key=True)
    item_id = Column(BigInteger, primary_key=True, autoincrement=False)
    temp_data_id = Column(
        BigInteger,
        ForeignKey("temp_data.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    availability = Column(SmallInteger, nullable=False, server_default=text("1"))
    is_deleted = Column(Boolean, nullable=False, server_default=text("false"))
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    created_by = Column(Integer, ForeignKey("admin_users.id"), nullable=True)
    updated_by = Column(Integer, ForeignKey("admin_users.id"), nullable=True)

    def __repr__(self):
        return f"<TempItem(store_id={self.store_id}, item_id={self.item_id}, availability={self.availability})>"
