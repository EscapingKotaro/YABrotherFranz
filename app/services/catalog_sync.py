# app/services/catalog_sync.py
import logging
import json
import re
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.catalog import SyncState, CatalogItem, Listing
from app.services.clients.factory import get_cndk_client, get_yandex_client
from app.config import settings

logger = logging.getLogger(__name__)

# 🔥 СНАЙПЕРСКИЙ РЕЖИМ: Заливаем ТОЛЬКО эти sellable_position_id
# Остальные 8000+ игр будут проигнорированы.
ALLOWED_POSITIONS = {
    "4695", "14643", "14303", "2763", "10031", "5759",
    "5763", "7543", "8503", "1723", "1727", "3127"
}




class CatalogSyncService:
    """
    Сервис синхронизации каталога CNDK → Яндекс Маркет.
    """
    
    def __init__(self):
        self.cndk_client = get_cndk_client()
        self.yandex_client = get_yandex_client()
        self._warehouse_id = None

    STOCK_COUNT = 100
    _ABBREV = {
            "EA","FC","PS","PS1","PS2","PS3","PS4","PS5","GTA","DLC","PC","XBOX",
            "VR","RPG","GOTY","HD","4K","8K","PLUS","PRO","ULTRA","ONLINE","I","II",
            "III","IV","V","VI","VII","VIII","IX","X","XI","XII","XIII",
        }
    _SMALL = {"of","the","and","a","an","for","to","in","on","or","at","by","de","la","du"}

    def _normalize_title(self, raw: str) -> str:
        if not raw:
            return raw
        out = []
        for i, word in enumerate(raw.split(" ")):
            core = re.sub(r"[^A-Za-z0-9]", "", word)
            if not core:
                out.append(word); continue
            cu = core.upper()
            if cu in self._ABBREV:
                new = cu
            elif i > 0 and cu in self._SMALL:
                new = core.lower()
            else:
                new = core.capitalize()
            out.append(word.replace(core, new))
        return " ".join(out)

async def restore_stocks_to_100(self, session: AsyncSession) -> dict:
    """
    Восстанавливает остатки до 100 для всех активных товаров, у которых refill_allowed == true.
    """
    from app.models.catalog import CatalogItem
    from sqlalchemy import select, and_

    logger.info("[CatalogSync] 🔍 Searching for items to restore stocks...")

    # 1. Получаем все активные товары из БД
    result = await session.execute(
        select(CatalogItem).where(
            and_(
                CatalogItem.is_active == True,
                CatalogItem.refill_allowed == True  # 🔥 Только если разрешено пополнение
            )
        )
    )
    items = result.scalars().all()

    if not items:
        logger.info("[CatalogSync] ✅ No items to restore")
        return {"restored": 0, "errors": 0}

    logger.info(f"[CatalogSync] 📦 Found {len(items)} active items with refill_allowed=true")

    # 2. Получаем warehouse ID (один раз для всех)
    warehouse_id = await self._get_or_create_warehouse_id()
    if not warehouse_id:
        logger.error("[CatalogSync] ❌ Cannot get warehouse_id")
        return {"restored": 0, "errors": len(items)}

    # 3. Формируем пакет для обновления (до 500 SKU за раз)
    stock_items = []
    restored_count = 0
    errors = 0

    for item in items:
        stock_items.append({
            "sku": item.shop_sku,  # Наш артикул (cndk-xxx-ps5-p2)
            "partnerWarehouseId": warehouse_id,
            "count": 100,  # 🔥 Восстанавливаем до 100
            "updatedAt": datetime.now(timezone.utc).isoformat()
        })

        # Пакет по 500 SKU
        if len(stock_items) >= 500:
            try:
                await self.yandex_client.update_stocks(
                    business_id=self.business_id,
                    stock_items=stock_items
                )
                restored_count += len(stock_items)
                logger.info(f"[CatalogSync] ✅ Restored {len(stock_items)} items (batch)")
                stock_items = []
            except Exception as e:
                errors += len(stock_items)
                logger.error(f"[CatalogSync] ❌ Batch error: {e}")
                stock_items = []

    # 4. Отправляем последний пакет (если есть)
    if stock_items:
        try:
            await self.yandex_client.update_stocks(
                business_id=self.business_id,
                stock_items=stock_items
            )
            restored_count += len(stock_items)
            logger.info(f"[CatalogSync] ✅ Restored {len(stock_items)} items (final batch)")
        except Exception as e:
            errors += len(stock_items)
            logger.error(f"[CatalogSync] ❌ Final batch error: {e}")

    return {"restored": restored_count, "errors": errors}


    async def _get_or_create_warehouse_id(self) -> Optional[int]:
        """
        Получает warehouse_id из конфига или создаёт через API.
        """
        # 🔥 Вариант 1: Из конфига (если есть)
        if hasattr(settings, 'yandex_warehouse_id') and settings.yandex_warehouse_id:
            return int(settings.yandex_warehouse_id)

        # 🔥 Вариант 2: Получаем через API (кэшируем в БД или Redis)
        try:
            warehouses = await self.yandex_client.get_warehouses(self.business_id)
            warehouse_list = warehouses.get("result", {}).get("warehouses", [])

            if warehouse_list:
                # Берём первый активный склад
                warehouse_id = warehouse_list[0].get("id")
                logger.info(f"[CatalogSync] 📦 Using warehouse_id: {warehouse_id}")
                return warehouse_id

            logger.error("[CatalogSync] ❌ No warehouses found")
            return None
        except Exception as e:
            logger.error(f"[CatalogSync] ❌ Error getting warehouses: {e}")
            return None

    async def _get_warehouse_id(self, business_id: str) -> int:
        if self._warehouse_id is not None:
            return self._warehouse_id
        try:
            resp = await self.yandex_client.get_warehouses(business_id)
            whs = resp.get("result", {}).get("warehouses", [])
            self._warehouse_id = whs[0]["id"] if whs else 1
        except Exception as e:
            logger.warning(f"[CatalogSync] ⚠️ Could not fetch warehouses ({e}), defaulting to 1")
            self._warehouse_id = 1
        return self._warehouse_id
    
    async def initialize_module(self, session: AsyncSession) -> dict:
        """Инициализация модуля при старте"""
        logger.info("[CatalogSync] Initializing module...")
        
        me_response = await self.cndk_client.get_me()
        channels = me_response.get("channels", [])
        
        if not channels:
            logger.warning("[CatalogSync] No channels available")
            return {"success": False, "error": "No channels"}
        
        logger.info(f"[CatalogSync] ✅ Found {len(channels)} channels")
        
        declaration = {
            "declaration_revision": 1,
            "operations": [{"name": "sync_slots", "expected_interval_minutes": 15}],
            "reads_removal_requests": True,
            "card_creating_operations": ["sync_slots"],
            "promotes_cards": False,
            "reuses_reserve_cards": False,
        }
        
        await self.cndk_client.declare_module(declaration)
        
        for channel in channels:
            channel_id = channel["id"]
            result = await session.execute(select(SyncState).where(SyncState.channel_id == channel_id))
            state = result.scalar_one_or_none()
            
            if not state:
                state = SyncState(channel_id=channel_id)
                session.add(state)
                await session.commit()
            
            executor_state = {
                "executor_state_revision": state.executor_state_revision,
                "enabled": channel.get("enabled", True),
                "write_capable": True,
                "preview_profile": None,
                "withheld_work_kinds": {},
            }
            await self.cndk_client.put_executor_state(channel_id, executor_state)
        
        logger.info("[CatalogSync] ✅ Module initialized")
        return {"success": True, "channels": [ch["id"] for ch in channels]}
    
    async def sync_channel(self, session: AsyncSession, channel_id: int) -> dict:
        """Основной цикл синхронизации канала с пагинацией для Снайперского режима"""
        logger.info(f"[CatalogSync] 🎯 Starting SNIPER MODE sync for channel {channel_id}")
        logger.info(f"[CatalogSync] Allowed IDs: {ALLOWED_POSITIONS}")
        
        result = await session.execute(select(SyncState).where(SyncState.channel_id == channel_id))
        sync_state = result.scalar_one_or_none()
        
        if not sync_state:
            logger.error(f"[CatalogSync] SyncState not found for channel {channel_id}")
            return {"success": False, "error": "SyncState not found"}
        
        # 🔥 В СНАЙПЕРСКОМ РЕЖИМЕ начинаем с начала каталога
        cursor = None
        
        target_slots = []
        total_scanned = 0
        found_ids = set()
        
        # 🔥 ЦИКЛ ПАГИНАЦИИ: Проходим по всем страницам пока не найдем все цели
        while True:
            slots_response = await self.cndk_client.get_slots(
                channel_id=channel_id,
                cursor=cursor,
                wait=0,
                presentation=True,
                # sellable_position_ids и publishing_or_covered убрали - они не работают
            )
            
            slots = slots_response.get("slots", [])
            total_scanned += len(slots)
            next_cursor = slots_response.get("next_cursor")
            
            # Ищем наши целевые слоты в текущей странице
            for s in slots:
                pos_id = str(s.get("sellable_position_id"))
                if pos_id in ALLOWED_POSITIONS and pos_id not in found_ids:
                    target_slots.append(s)
                    found_ids.add(pos_id)
                    logger.info(f"[CatalogSync] 🎯 Found target slot: {pos_id}")
            
            # 🔥 Если нашли все 12 целей — останавливаемся досрочно
            if len(found_ids) == len(ALLOWED_POSITIONS):
                logger.info(f"[CatalogSync] 🎯 Found all {len(target_slots)} target slots early!")
                break
            
            # Если нет следующей страницы — конец каталога
            if not next_cursor:
                break
            
            cursor = next_cursor
        
        logger.info(f"[CatalogSync] 📥 Scanned {total_scanned} total slots, found {len(target_slots)} target slots")
        
        sync_state.next_cursor = next_cursor
        sync_state.last_sync_at = datetime.now(timezone.utc)
        await session.commit()
        
        if not target_slots:
            logger.warning(f"[CatalogSync] ⚠️ No target slots found in entire catalog")
            return {"success": True, "processed": 0}
        
        stats = {"created": 0, "updated": 0, "withdrawn": 0, "errors": 0}
        reports = []
        
        for slot in target_slots:
            try:
                report = await self._process_slot(session, channel_id, slot)
                if report:
                    reports.append(report)
                    if report["status"] == "published":
                        stats["created" if not report.get("_updated") else "updated"] += 1
            except Exception as e:
                logger.error(f"[CatalogSync] ❌ Error processing slot {slot.get('id')}: {e}", exc_info=True)
                stats["errors"] += 1
                await session.rollback()
        
        if reports:
            for i in range(0, len(reports), 500):
                await self.cndk_client.send_listing_reports(channel_id, reports[i:i+500])
        
        logger.info(f"[CatalogSync] ✅ Sync completed: {stats}")
        return {"success": True, **stats}
    async def _process_slot(self, session: AsyncSession, channel_id: int, slot: dict) -> Optional[dict]:
        """Обработка одного снайперского слота"""
        slot_id = slot["id"]
        publish = slot.get("publish", False)
        withdraw = slot.get("withdraw", False)
        stale = slot.get("stale", False)
        reason = slot.get("reason")
        presentation = slot.get("presentation") or {}
        presentation_reason = presentation.get("reason")
        
        listings = slot.get("listings", [])
        existing_listing = next((l for l in listings if l.get("status") not in ["removed"]), None)
        
        if stale and not withdraw:
            return None
        if withdraw:
            return await self._withdraw_listing(session, channel_id, slot, existing_listing) if existing_listing else None
        if not publish or reason or presentation_reason:
            logger.warning(f"[CatalogSync] ⚠️ Slot {slot_id} skipped: publish={publish}, reason={reason}")
            return None
        
        if existing_listing:
            return await self._update_listing(session, channel_id, slot, existing_listing)
        else:
            return await self._create_listing(session, channel_id, slot)
    
    async def _create_listing(self, session: AsyncSession, channel_id: int, slot: dict) -> dict:
        slot_id = slot["id"]
        sellable_position_id = slot.get("sellable_position_id")
        presentation = slot.get("presentation") or {}
        target = slot.get("target", {})
        axis = slot.get("axis_values", {})

        platform = axis.get("platform", "other")
        tier = axis.get("tier", "standard")
        console_map = {"psn": "ps5", "nintendo": "switch", "xbox": "xbox", "steam": "pc"}
        console = console_map.get(platform, platform)
        external_id = f"cndk-{sellable_position_id}-{console}-p2"

        vendor_map = {"psn": "PlayStation", "nintendo": "Nintendo", "xbox": "Xbox", "steam": "Steam"}
        vendor = vendor_map.get(platform, "Digital Distribution")

        # 🔥 НОРМАЛИЗУЕМ НАЗВАНИЕ (EA SPORTS FC -> EA Sports FC)
        raw_title = slot.get("product_variant_name") or slot.get("product_name") or "Цифровая игра"
        title = self._normalize_title(raw_title)

        raw_text = (presentation.get("text") or "").strip()
        description = raw_text if raw_text else "Цифровой ключ активации. Мгновенная доставка на email после оплаты."
        pictures = [img["url"] for img in presentation.get("gallery", []) if img.get("url")]

        logger.info(f"[CatalogSync] 🚀 Creating Yandex offer: {external_id}")
        logger.info(f"[CatalogSync] 📝 Title: '{title}' | Vendor: {vendor} | Images: {len(pictures)} | Price: {target.get('amount')} {target.get('currency')}")

        yandex_offer_mapping = {
            "offer": {
                "offerId": external_id,
                "name": title[:256],
                "marketCategoryId": 70299218,
                "category": "Видеоигры",
                "vendor": vendor,
                "description": description[:4000],
                "pictures": pictures[:10],
                "downloadable": True,
                "type": "DEFAULT",
                "adult": False,
                "markingDeclared": False,
            },
            "mapping": {"cardStatus": "NO_CARD_NEED_CONTENT"},
        }

        business_id = settings.yandex_accounts[0].business_id
        try:
            await self.yandex_client.update_offer_mappings(business_id, [yandex_offer_mapping])
            logger.info(f"[YANDEX] ✅ Offer created/updated {external_id}")

            price_value = float(target.get("amount", 0))
            yandex_currency = "RUR" if target.get("currency", "RUB") == "RUB" else target.get("currency", "RUB")
            await self.yandex_client.update_prices(business_id, [{
                "offerId": external_id,
                "price": {"value": price_value, "currencyId": yandex_currency},
            }])
            logger.info(f"[YANDEX] ✅ Price {price_value} {yandex_currency} set for {external_id}")

            # 🔥 ОСТАТКИ ПО 100
            wh_id = await self._get_warehouse_id(business_id)
            await self.yandex_client.update_stocks(business_id, [{
                "sku": external_id,
                "partnerWarehouseId": wh_id,
                "count": self.STOCK_COUNT,
                "updatedAt": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
            }])
            logger.info(f"[YANDEX] ✅ Stock {self.STOCK_COUNT} set for {external_id} (warehouse {wh_id})")
        except Exception as e:
            logger.error(f"[YANDEX] ❌ Failed to process offer {external_id}: {e}")
            raise e

        # 🔥 СОХРАНЕНИЕ В БД БЕЗ ON CONFLICT (SELECT -> UPDATE/INSERT)
        existing_item = (await session.execute(
            select(CatalogItem).where(
                CatalogItem.channel_id == channel_id,
                CatalogItem.channel_slot_id == slot_id,
            )
        )).scalar_one_or_none()
        if existing_item:
            existing_item.sellable_position_id = sellable_position_id
            existing_item.product_name = slot.get("product_name")
            existing_item.product_variant_name = slot.get("product_variant_name")
            existing_item.target_amount = target.get("amount")
            existing_item.target_currency = target.get("currency")
            existing_item.presentation_title = title
            existing_item.presentation_text = description
            existing_item.presentation_gallery = pictures
            existing_item.publish = True
        else:
            session.add(CatalogItem(
                channel_id=channel_id, channel_slot_id=slot_id,
                sellable_position_id=sellable_position_id,
                product_name=slot.get("product_name"),
                product_variant_name=slot.get("product_variant_name"),
                target_amount=target.get("amount"), target_currency=target.get("currency"),
                presentation_title=title, presentation_text=description,
                presentation_gallery=pictures, publish=True,
            ))

        existing_listing = (await session.execute(
            select(Listing).where(Listing.external_id == external_id)
        )).scalar_one_or_none()
        if existing_listing:
            existing_listing.covered_channel_slot_ids = [slot_id]
            existing_listing.price_sellable_position_id = sellable_position_id
            existing_listing.status = "published"
            existing_listing.reported_price_amount = target.get("amount")
            existing_listing.reported_price_currency = target.get("currency")
            existing_listing.presentation_title = title
            existing_listing.presentation_text = description
            existing_listing.presentation_images = pictures
            existing_listing.consecutive_error_count = 0
        else:
            session.add(Listing(
                channel_id=channel_id, external_id=external_id,
                covered_channel_slot_ids=[slot_id],
                price_sellable_position_id=sellable_position_id,
                status="published",
                reported_price_amount=target.get("amount"),
                reported_price_currency=target.get("currency"),
                presentation_title=title, presentation_text=description,
                presentation_images=pictures,
            ))
        await session.commit()

        return {
            "report_id": f"{external_id}:{datetime.now(timezone.utc).isoformat()}",
            "external_id": external_id, "status": "published",
            "covered": [slot_id], "price_sellable_position_id": sellable_position_id,
            "reported_price": target, "_updated": False,
        }

    async def _update_listing(self, session: AsyncSession, channel_id: int, slot: dict, existing_listing: dict) -> dict:
        """Реальный апдейт в Яндексе: карточка + цена + остатки."""
        slot_id = slot["id"]
        external_id = existing_listing["external_id"]
        presentation = slot.get("presentation") or {}
        target = slot.get("target", {})
        axis = slot.get("axis_values", {})

        raw_title = slot.get("product_variant_name") or slot.get("product_name") or "Цифровая игра"
        title = self._normalize_title(raw_title)
        raw_text = (presentation.get("text") or "").strip()
        description = raw_text if raw_text else "Цифровой ключ активации. Мгновенная доставка на email после оплаты."
        pictures = [img["url"] for img in presentation.get("gallery", []) if img.get("url")]
        platform = axis.get("platform", "other")
        vendor_map = {"psn": "PlayStation", "nintendo": "Nintendo", "xbox": "Xbox", "steam": "Steam"}
        vendor = vendor_map.get(platform, "Digital Distribution")

        yandex_offer_mapping = {
            "offer": {
                "offerId": external_id, "name": title[:256],
                "marketCategoryId": 70299218, "category": "Видеоигры",
                "vendor": vendor, "description": description[:4000],
                "pictures": pictures[:10], "downloadable": True,
                "type": "DEFAULT", "adult": False, "markingDeclared": False,
            },
            "mapping": {"cardStatus": "NO_CARD_NEED_CONTENT"},
        }

        business_id = settings.yandex_accounts[0].business_id
        try:
            await self.yandex_client.update_offer_mappings(business_id, [yandex_offer_mapping])
            price_value = float(target.get("amount", 0))
            yandex_currency = "RUR" if target.get("currency", "RUB") == "RUB" else target.get("currency", "RUB")
            await self.yandex_client.update_prices(business_id, [{
                "offerId": external_id,
                "price": {"value": price_value, "currencyId": yandex_currency},
            }])
            wh_id = await self._get_warehouse_id(business_id)
            await self.yandex_client.update_stocks(business_id, [{
                "sku": external_id, "partnerWarehouseId": wh_id,
                "count": self.STOCK_COUNT,
                "updatedAt": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
            }])
            logger.info(f"[YANDEX] ✅ Updated offer+price+stock {external_id} | Price {price_value} | Stock {self.STOCK_COUNT}")
        except Exception as e:
            logger.error(f"[YANDEX] ❌ Failed to update offer {external_id}: {e}")
            raise e

        existing_listing_obj = (await session.execute(
            select(Listing).where(Listing.external_id == external_id)
        )).scalar_one_or_none()
        if existing_listing_obj:
            existing_listing_obj.reported_price_amount = target.get("amount")
            existing_listing_obj.reported_price_currency = target.get("currency")
            existing_listing_obj.presentation_title = title
            existing_listing_obj.presentation_text = description
            existing_listing_obj.presentation_images = pictures
            await session.commit()

        return {
            "report_id": f"{external_id}:{datetime.now(timezone.utc).isoformat()}",
            "external_id": external_id, "status": "published",
            "covered": existing_listing.get("covered_channel_slot_ids", [slot_id]),
            "price_sellable_position_id": slot["sellable_position_id"],
            "reported_price": target, "_updated": True,
        }
    
    async def _withdraw_listing(self, session: AsyncSession, channel_id: int, slot: dict, existing_listing: dict) -> dict:
        """Снятие карточки с продажи"""
        external_id = existing_listing["external_id"]
        logger.info(f"[CatalogSync] 🗑️ Withdrawing Yandex offer: {external_id}")
        
        result = await session.execute(select(Listing).where(Listing.external_id == external_id))
        listing = result.scalar_one_or_none()
        if listing:
            listing.status = "removed"
            await session.commit()
            
        return {
            "report_id": f"{external_id}:{datetime.now(timezone.utc).isoformat()}",
            "external_id": external_id,
            "status": "removed",
            "covered": existing_listing.get("covered_channel_slot_ids", []),
        }
    
    async def process_removal_requests(self, session: AsyncSession, channel_id: int) -> dict:
        """Обработка запросов на снятие от CNDK"""
        logger.info(f"[CatalogSync] Processing removal requests for channel {channel_id}")
        # ... (оставляем как было, это не мешает снайперскому режиму)
        return {"success": True, "processed": 0}
