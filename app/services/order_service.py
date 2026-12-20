import uuid
import math
import logging
from datetime import date, datetime, timezone
from typing import Dict

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.db.models.order import (
    Order,
    OrderItem,
    OrderItemStatus,
    OrderType,
    PaymentStatus,
    KdsStatus,
)
from app.db.models.kot_counter import KotCounter
from app.db.models.store import Store
from app.db.schemas.order import OrderCreateRequest
from app.services.catalog_service import CatalogService
from app.services.petpooja_payload_builder import PetpoojaPayloadBuilder
from app.utils.petpooja import PetpoojaClient, PetpoojaCredentials
from app.utils.takeaway_charges import compute_takeaway_charges
from app.core.logger import bind_log_context, log_event
from app.menu.constants import MENU_SOURCE_TEMP

logger = logging.getLogger(__name__)

# Petpooja `item_categoryid` values: items in these categories skip KDS/TMS (auto COLLECTED at order create).
# extras 9593393, coffee 9534540, and 9593400 (per store menu mapping).
KDS_TMS_IGNORE_CATEGORY_IDS = frozenset({"9593393", "9534540", "9593400"})

# Categories excluded from per-item takeaway chargeable qty (coffee 9534540 is NOT here — coffee pays takeaway).
TAKEAWAY_EXCLUDED_CATEGORY_IDS = frozenset({"9593393", "9593400"})


class OrderService:
    def __init__(
            self,
            db: AsyncSession,
            catalog_service: CatalogService,
            petpooja_client: PetpoojaClient | None,
            store: Store,
            petpooja_creds: PetpoojaCredentials | None,
    ):
        self.db = db
        self.catalog = catalog_service
        self.petpooja = petpooja_client
        self.store = store
        self.petpooja_creds = petpooja_creds

    # --- 1. Order Creation Logic ---
    async def create_order(self, request: OrderCreateRequest) -> Order:
        """
        Orchestrates order creation: Fetch Catalog -> Calculate Totals -> Generate KOT -> Save DB
        """
        # 1. Fetch & Validate Catalog
        catalog_data = await self.catalog.get_catalog(request.channel, self.db)
        sku_map = {item["skuCode"]: item for item in catalog_data.get("items", [])}
        tax_map = {t["taxTypeId"]: float(t["percentage"]) for t in catalog_data.get("taxTypes", [])}

        # 2. Recalculate Totals
        backend_total_exc = 0.0
        backend_total_inc = 0.0
        takeaway_chargeable_qty_sum = 0
        items_for_db = []

        for item_req in request.items:
            catalog_item = sku_map.get(item_req.sku_code)
            if not catalog_item:
                raise ValueError(f"Invalid item SKU code: {item_req.sku_code}")

            quantity = item_req.quantity
            item_category_id = str(catalog_item.get("categoryId", ""))
            # Mixed orders: packing charges only for lines that are actually parcel.
            line_type = item_req.order_type or request.order_type
            if line_type == OrderType.TAKEAWAY and item_category_id not in TAKEAWAY_EXCLUDED_CATEGORY_IDS:
                takeaway_chargeable_qty_sum += quantity
            skip_kds_tms = item_category_id in KDS_TMS_IGNORE_CATEGORY_IDS

            # Resolve base price OR variation price
            unit_price = float(catalog_item.get("price", 0.0))
            if item_req.variation_id:
                for var in catalog_item.get("variation", []):
                    if str(var.get("id")) == str(item_req.variation_id):
                        unit_price = float(var.get("price", 0.0))
                        break

            # Resolve addon prices
            addon_price_total = 0.0
            addon_items_list = []
            if item_req.addon_items:
                # Need an index to find the price of the addon item
                addon_index = {
                    str(item["addonitemid"]): float(item.get("addonitem_price", 0.0))
                    for ag in catalog_data.get("addongroups", [])
                    for item in ag.get("addongroupitems", [])
                }
                
                for addon in item_req.addon_items:
                    addon_items_list.append(addon.model_dump())
                    price = addon_index.get(str(addon.addon_item_id), 0.0)
                    addon_price_total += price * addon.quantity

            # The full unit price for KTR internal database includes base + addons
            full_unit_price = unit_price + addon_price_total
            line_total_price = full_unit_price * quantity

            line_tax = 0.0
            if not catalog_item.get("isPriceIncludesTax", False):
                for tax_id in catalog_item.get("taxTypeIds", []):
                    tax_pct = tax_map.get(tax_id, 0.0)
                    line_tax += line_total_price * (tax_pct / 100.0)

            backend_total_exc += line_total_price
            backend_total_inc += line_total_price + line_tax

            items_for_db.append({
                "sku_code": item_req.sku_code,
                "item_name": catalog_item.get("itemName"),
                "quantity": quantity,
                # We save final calculated unit price for the DB
                "unit_price": full_unit_price,
                "variation_id": item_req.variation_id,
                "addon_items": addon_items_list,
                # Stored only when it differs from the order, so single-type orders look as before.
                "order_type": item_req.order_type if item_req.order_type not in (None, request.order_type) else None,
                "options": list(item_req.options),
                "note": (item_req.note or "").strip() or None,
                "initial_order_status": (
                    OrderItemStatus.COLLECTED
                    if skip_kds_tms
                    else OrderItemStatus.NOT_ACCEPTED
                ),
            })

        # Zero when no line is parcel (plain dine-in), so the old DINEIN rule still holds.
        tw_exc, tw_inc = compute_takeaway_charges(takeaway_chargeable_qty_sum)
        client_sent = (
            abs(request.takeaway_charges_without_tax) > 0.01
            or abs(request.takeaway_charges_with_tax) > 0.01
        )
        if client_sent:
            if abs(request.takeaway_charges_without_tax - tw_exc) > 0.05 or abs(
                request.takeaway_charges_with_tax - tw_inc
            ) > 0.05:
                raise ValueError(
                    "Takeaway charges must match server calculation: "
                    f"takeaway_charges_without_tax={tw_exc:.2f}, "
                    f"takeaway_charges_with_tax={tw_inc:.2f}"
                )

        backend_total_exc += tw_exc
        backend_total_inc += tw_inc

        # Resolve discount if discount_id is supplied
        discount_applied = False
        discount_id = None
        discount_amount = 0.0
        discount_code = None
        discount_type = None
        discount_value = None

        if request.discount_id:
            from app.services.discount_service import DiscountService
            ds = DiscountService(self.db)
            discount_row = await ds.get_discount(request.discount_id)
            if discount_row:
                # Validate discount for this order
                val_res = await ds.validate_discount(
                    application_type=discount_row.application_type,
                    code=discount_row.code,
                    store_id=self.store.id,
                    cart_amount=backend_total_inc
                )
                if val_res.get("valid"):
                    discount_applied = True
                    discount_id = discount_row.id
                    discount_amount = val_res.get("discount_amount", 0.0)
                    discount_code = discount_row.code
                    discount_type = discount_row.discount_type
                    discount_value = val_res.get("discount_value", 0.0)
                else:
                    raise ValueError(f"Discount validation failed: {val_res.get('message')}")
            else:
                raise ValueError(f"Discount with id {request.discount_id} not found.")

        # Subtract discount amount from backend_total_inc and backend_total_exc
        # Cap subtraction at 0
        if discount_applied and discount_amount > 0:
            backend_total_inc = max(0.0, backend_total_inc - discount_amount)
            backend_total_exc = max(0.0, backend_total_exc - discount_amount)

        # 3. Generate IDs
        full_uuid = str(uuid.uuid4()).upper()
        order_id = f"KTR-{full_uuid[0:8]}{full_uuid[10:12]}"

        # 4. Create order header (lines live in `order_items`)
        new_order = Order(
            store_id=self.store.id,
            order_id=order_id,
            channel=request.channel,
            order_type=request.order_type,
            items=[],
            total_amount_exclude_tax=math.ceil(backend_total_exc),
            total_amount_include_tax=math.ceil(backend_total_inc),
            takeaway_charges_exclude_tax=tw_exc,
            takeaway_charges_include_tax=tw_inc,
            kot_date=None,
            kot_number=None,
            kot_code=None,
            payment_status=PaymentStatus.PENDING,
            kds_status=KdsStatus.NOT_POSTED,
            is_discount_applied=discount_applied,
            discount_id=discount_id,
            discount_amount=discount_amount,
            discount_code=discount_code,
            discount_type=discount_type,
            discount_value=discount_value,
        )

        self.db.add(new_order)
        await self.db.flush()

        for spec in items_for_db:
            self.db.add(
                OrderItem(
                    order_id=new_order.id,
                    item_skuid=spec["sku_code"],
                    item_name=(spec.get("item_name") or "")[:512],
                    quantity=int(spec["quantity"]),
                    items_need_be_ready=(
                        0
                        if spec.get("initial_order_status") == OrderItemStatus.COLLECTED
                        else int(spec["quantity"])
                    ),
                    items_need_be_collected=0,
                    price=spec["unit_price"],
                    variation_id=spec.get("variation_id"),
                    addon_items=spec.get("addon_items") or [],
                    order_type=spec.get("order_type"),
                    options=spec.get("options") or [],
                    note=spec.get("note"),
                    order_status=spec.get("initial_order_status", OrderItemStatus.NOT_ACCEPTED),
                )
            )

        await self.db.commit()
        await self.db.refresh(new_order)
        bind_log_context(order_id=order_id, store_id=self.store.id)
        log_event(
            logger,
            "order.created",
            f"Order {order_id} created: {len(items_for_db)} lines, ₹{new_order.total_amount_include_tax}",
            order_type=request.order_type.value,
            channel=request.channel,
            lines=[
                {
                    "item": spec.get("item_name"),
                    "qty": spec["quantity"],
                    **({"order_type": spec["order_type"].value} if spec.get("order_type") else {}),
                    **({"options": spec["options"]} if spec.get("options") else {}),
                    **({"note": spec["note"]} if spec.get("note") else {}),
                }
                for spec in items_for_db
            ],
            total_include_tax=float(new_order.total_amount_include_tax),
            takeaway_charges=tw_inc,
            discount_code=discount_code,
            discount_amount=discount_amount or None,
        )
        return new_order

    async def _generate_next_kot(self) -> tuple[date, int, str]:
        today = date.today()
        stmt = (
            select(KotCounter)
            .where(KotCounter.store_id == self.store.id, KotCounter.kot_date == today)
            .with_for_update()
        )
        result = await self.db.execute(stmt)
        counter = result.scalar_one_or_none()

        if counter is None:
            counter = KotCounter(store_id=self.store.id, kot_date=today, last_number=0)
            self.db.add(counter)
            await self.db.flush()

        counter.last_number += 1
        return today, counter.last_number, f"KTR-{counter.last_number}"

    async def assign_kot_if_needed(self, order: Order) -> Order:
        if order.kot_code is None:
            kot_date, kot_number, kot_code = await self._generate_next_kot()
            order.kot_date = kot_date
            order.kot_number = kot_number
            order.kot_code = kot_code
            await self.db.commit()
            await self.db.refresh(order)
            log_event(logger, "order.kot_assigned", f"Token {kot_code} assigned to {order.order_id}",
                      order_id=order.order_id, kot_code=kot_code)
        return order

    # --- 2. KDS Posting Logic ---
    async def sync_order_to_kds(self, order: Order) -> tuple[bool, str | None]:
        """
        Posts the order to Petpooja. Stores on the in-house menu (menu_source = 'temp') don't use
        Petpooja any more: the push is skipped and kds_status stays NOT_POSTED.
        """
        if self.store.menu_source == MENU_SOURCE_TEMP or self.petpooja is None:
            log_event(logger, "petpooja.sync_skipped",
                      f"{order.order_id} not sent to Petpooja (store uses the in-house menu)",
                      order_id=order.order_id, store_id=self.store.id)
            return False, None

        stmt = (
            select(Order)
            .options(selectinload(Order.line_items))
            .where(Order.id == order.id)
        )
        row = (await self.db.execute(stmt)).scalar_one_or_none()
        if not row:
            logger.error("sync_order_to_kds: order id=%s not found", getattr(order, "id", None))
            return False, None
        order = row
        bind_log_context(order_id=order.order_id, store_id=order.store_id)

        if order.kds_status == KdsStatus.POSTED:
            return True, order.kds_invoice_id

        log_event(logger, "petpooja.sync_started", f"Sending {order.order_id} to Petpooja",
                  previous_kds_status=order.kds_status.value if order.kds_status else None)

        try:
            catalog = await self.catalog.get_catalog(order.channel, self.db)
        except Exception as e:
            logger.error("Petpooja sync: catalog unavailable for %s", order.order_id, exc_info=True,
                         extra={"extra_data": {"event": "petpooja.sync_failed", "stage": "catalog"}})
            await self._update_kds_status(order, KdsStatus.FAILED, f"Catalog error: {e}")
            return False, None

        try:
            payload = self._construct_petpooja_payload(order, catalog)
        except Exception as e:
            logger.error("Petpooja sync: could not build payload for %s", order.order_id, exc_info=True,
                         extra={"extra_data": {"event": "petpooja.sync_failed", "stage": "payload"}})
            await self._update_kds_status(order, KdsStatus.FAILED, f"Payload build error: {e}")
            return False, None

        order.kds_last_attempt_at = datetime.now(timezone.utc)
        order.kds_status = KdsStatus.PENDING
        await self.db.commit()

        try:
            response = await self.petpooja.save_order(payload)
            success = response.get("success")
            message = response.get("message")

            # Petpooja returns "success": "1" for successful orders
            if success == "1" or success == 1:
                # Extract the server-side order ID from response
                # Petpooja typically returns the order ID in the response
                server_order_id = response.get("orderID") or response.get("order_id") or order.order_id
                await self._update_kds_status(order, KdsStatus.POSTED, None, server_order_id)
                log_event(logger, "petpooja.sync_success", f"{order.order_id} accepted by Petpooja",
                          petpooja_order_id=server_order_id)
                return True, server_order_id
            else:
                error_msg = message or "Unknown error"
                await self._update_kds_status(order, KdsStatus.FAILED, error_msg)
                log_event(logger, "petpooja.sync_failed", f"Petpooja rejected {order.order_id}: {error_msg}",
                          level=logging.ERROR, stage="save_order", petpooja_response=response)
                return False, None

        except Exception as e:
            await self._update_kds_status(order, KdsStatus.FAILED, str(e))
            logger.error("Petpooja sync error for %s: %s", order.order_id, e, exc_info=True,
                         extra={"extra_data": {"event": "petpooja.sync_failed", "stage": "request"}})
            return False, None

    def _construct_petpooja_payload(self, order: Order, catalog: Dict) -> Dict:
        """
        Delegates payload construction to PetpoojaPayloadBuilder.
        CatalogService is already injected and uses Redis caching, so re-use is efficient.
        """
        return PetpoojaPayloadBuilder(
            order,
            catalog,
            menu_sharing_code=self.petpooja_creds.menu_sharing_code,
            callback_url=self.petpooja_creds.callback_url,
            res_name=self.store.store_name,
        ).build()

    async def _update_kds_status(self, order: Order, status: KdsStatus, error: str = None, invoice_id: str = None):
        """Update order KDS status and related fields."""
        order.kds_status = status
        order.kds_last_attempt_at = datetime.now(timezone.utc)
        if error:
            order.kds_last_error = error
        if invoice_id:
            order.kds_invoice_id = invoice_id
        await self.db.commit()
        await self.db.refresh(order)
