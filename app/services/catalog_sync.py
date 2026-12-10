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

# 🔥 СНАЙПЕРСКИЙ РЕЖИМ ОТКЛЮЧЕН — публикуем всё что готово
# ALLOWED_POSITIONS = {...}  # ЗАКОММЕНТИРОВАНО

BAD_INTENTS = {
    "filtered_out", "no_price", "variant_disabled", "variant_hidden",
    "product_disabled", "not_publishable", "delisted_confirmed"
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
        """Синхронизация канала: публикуем ВСЁ что готово (publish=True, нет bad_intents, есть цена)"""
        logger.info(f"[CatalogSync] 🚀 Starting FULL sync for channel {channel_id}")

        result = await session.execute(select(SyncState).where(SyncState.channel_id == channel_id))
        sync_state = result.scalar_one_or_none()
        if not sync_state:
            logger.error(f"[CatalogSync] SyncState not found for channel {channel_id}")
            return {"success": False, "error": "SyncState not found"}

        cursor = None
        total_scanned = 0
        total_published = 0
        total_skipped = 0
        total_errors = 0

        max_items = 13  # или установи нужное число, например 100


        # 🔥 Идём по ВСЕМУ каталогу
        while True:
            slots_response = await self.cndk_client.get_slots(
                channel_id=channel_id,
                cursor=cursor,
                wait=0,
                presentation=True,
                publishing_or_covered=True,  # CNDK сам отфильтрует publish=False
            )

            slots = slots_response.get("slots", [])
            total_scanned += len(slots)
            next_cursor = slots_response.get("next_cursor")

            if total_scanned % 1000 == 0:
                logger.info(f"[CatalogSync] 📊 Progress: scanned {total_scanned}, published {total_published}, skipped {total_skipped}")

            for slot in slots:
                # Дополнительная фильтрация на всякий случай
                if not slot.get("publish", False):
                    total_skipped += 1
                    continue
                if slot.get("intent_reason") in BAD_INTENTS:
                    total_skipped += 1
                    continue
                if not slot.get("target"):
                    total_skipped += 1
                    continue

                try:
                    report = await self._process_slot(session, channel_id, slot)
                    if report and report["status"] == "published":
                        total_published += 1
                except Exception as e:
                    logger.error(f"[CatalogSync] ❌ Error processing slot {slot.get('id')}: {e}")
                    total_errors += 1
                    await session.rollback()


                if max_items and total_published >= max_items:
                    logger.info(f"[CatalogSync] Reached limit {max_items}, stopping")
                    break

            if not next_cursor:
                break
            cursor = next_cursor

        logger.info(f"[CatalogSync] ✅ Sync completed: scanned={total_scanned}, published={total_published}, skipped={total_skipped}, errors={total_errors}")
        return {"success": True, "scanned": total_scanned, "published": total_published, "skipped": total_skipped, "errors": total_errors}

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
    
    def _build_offer_params(self, slot: dict, title: str, vendor: str, external_id: str) -> dict:
        """
        Построение параметров карточки с реальными parameterValues для рейтинга 90+.
        Все ID взяты из POST /v2/category/70299218/parameters.
        """
        axis = slot.get("axis_values", {})
        platform = axis.get("platform", "").lower()
        tier = axis.get("tier", "").lower()
        price_group = axis.get("price_group", "")
        presentation = slot.get("presentation") or {}

        # === БАЗОВЫЕ ДАННЫЕ ===
        raw_text = (presentation.get("text") or "").strip()
        description = raw_text if raw_text else "Цифровой ключ активации. Мгновенная доставка на email после оплаты."
        pictures = [img["url"] for img in presentation.get("gallery", []) if img.get("url")]

        # === product_name для серии и издания ===
        product_name = slot.get("product_name") or slot.get("product_variant_name") or title

        # =========================================================
        # ПАРАМЕТРЫ (parameterValues) — реальные ID из Яндекса
        # =========================================================
        parameter_values = []

        # 1. Жанр (id: 45130450, ENUM, multivalue) — дефолт "экшн"
        parameter_values.append({"parameterId": 45130450, "valueId": 50208421})  # экшн

        # 2. Игровая серия (id: 45130731, ENUM, allowCustomValues) — название игры
        parameter_values.append({"parameterId": 45130731, "value": product_name[:100]})

        # 3. Возрастное ограничение (id: 22393017, ENUM) — 18+
        parameter_values.append({"parameterId": 22393017, "valueId": 40466778})  # 18+

        # 4. Единиц в одной упаковке (id: 14805583, NUMERIC) — 1 шт
        parameter_values.append({"parameterId": 14805583, "value": "1"})

        # 5. Количество упаковок (id: 33663230, NUMERIC) — 1
        parameter_values.append({"parameterId": 33663230, "value": "1"})

        # 6. Платформа (id: 45128695, ENUM, multivalue)
        # Маппинг на реальные valueId из справочника Яндекса
        platform_value_id = self._get_platform_value_id(platform, price_group, slot)
        if platform_value_id:
            parameter_values.append({"parameterId": 45128695, "valueId": platform_value_id})

        # 7. Вид поставки (id: 37693330, ENUM) — электронный ключ
        parameter_values.append({"parameterId": 37693330, "valueId": 39982970})  # электронный ключ

        # 8. Локализация (id: 27142411, ENUM) — из has_russian_language
        has_ru = slot.get("has_russian_language", False)
        if has_ru:
            parameter_values.append({"parameterId": 27142411, "valueId": 41823994})  # полностью на русском
        else:
            parameter_values.append({"parameterId": 27142411, "valueId": 28729028})  # английский язык

        # 9. Тип издания (id: 45132091, ENUM, multivalue) — из tier
        # always: цифровое (50219208)
        parameter_values.append({"parameterId": 45132091, "valueId": 50219208})  # цифровое
        if tier == "premium":
            parameter_values.append({"parameterId": 45132091, "valueId": 50219210})  # коллекционное
        else:
            parameter_values.append({"parameterId": 45132091, "valueId": 50219212})  # стандартное

        # 10. Издание (id: 45130810, ENUM, allowCustomValues) — название игры
        parameter_values.append({"parameterId": 45130810, "value": product_name[:100]})

        # 11. Сервис активации (id: 37972050, ENUM) — без сервиса
        parameter_values.append({"parameterId": 37972050, "valueId": 50218425})  # без сервиса активации

        # 12. Территория активации (id: 37919810, ENUM) — все страны
        parameter_values.append({"parameterId": 37919810, "valueId": 39017223})  # все страны

        # 13. Инструкция по активации (id: 16382542, TEXT)
        activation_text = (
            "После оплаты вам придет электронный код подтверждения на указанный email. "
            "Свяжитесь с нами через чат с продавцом, и наш оператор поможет активировать "
            "игру на вашей консоли. Активация возможна ежедневно с 9:00 до 23:30 МСК."
        )
        parameter_values.append({"parameterId": 16382542, "value": activation_text})

        # 14. Системные требования (id: 83913097, TEXT) — консоль
        platform_display = self._get_platform_display(platform, price_group, slot)
        sys_req_text = f"Требуется {platform_display}. Наличие аккаунта в соответствующем магазине (PlayStation Store, Nintendo eShop, Xbox Store или Steam) и подключения к интернету."
        parameter_values.append({"parameterId": 83913097, "value": sys_req_text})

        return {
            "offer": {
                "offerId": external_id,
                "name": title[:256],
                "marketCategoryId": 70299218,  # Видеоигры
                "vendor": vendor,
                "description": description[:6000],
                "pictures": pictures[:10],
                "downloadable": True,
                "type": "DEFAULT",
                "adult": False,
                "markingDeclared": False,
                # 🔥 ПРАВИЛЬНОЕ ПОЛЕ: parameterValues (не parameters!)
                "parameterValues": parameter_values,
            },
            "mapping": {"cardStatus": "NO_CARD_NEED_CONTENT"},
        }

    def _get_platform_value_id(self, platform: str, price_group: str, slot: dict) -> int:
        """Возвращает valueId для параметра Платформа (id: 45128695)"""
        consoles = slot.get("product_variant_consoles", [])

        if platform == "psn":
            if price_group == "ps4_only":
                return 50197069   # PlayStation 4
            else:
                return 50197080   # PlayStation 5
        elif platform == "nintendo":
            if "switch_2" in consoles and "switch" not in consoles:
                return 72552698   # Nintendo Switch 2
            else:
                return 50197065   # Nintendo Switch
        elif platform == "xbox":
            # Проверяем консоль
            if "xbox_one" in consoles and "xbox_series" not in consoles:
                return 50197072   # Xbox One
            elif "xbox_series" in consoles and "xbox_one" in consoles:
                return 50197084   # Xbox Series X|S
            elif "xbox_series" in consoles:
                return 50303615   # Xbox Series X
            else:
                return 50197084   # Xbox Series X|S (default)
        elif platform == "steam":
            return 50197066       # PC

        return None

    def _get_platform_display(self, platform: str, price_group: str, slot: dict) -> str:
        """Человекочитаемое название платформы для текстовых полей"""
        consoles = slot.get("product_variant_consoles", [])

        if platform == "psn":
            if price_group == "ps4_only":
                return "PlayStation 4"
            return "PlayStation 4 / PlayStation 5"
        elif platform == "nintendo":
            if "switch_2" in consoles and "switch" not in consoles:
                return "Nintendo Switch 2"
            return "Nintendo Switch"
        elif platform == "xbox":
            if "xbox_one" in consoles and "xbox_series" not in consoles:
                return "Xbox One"
            elif "xbox_series" in consoles and "xbox_one" in consoles:
                return "Xbox One / Xbox Series X|S"
            return "Xbox Series X|S"
        elif platform == "steam":
            return "PC (Steam)"
        return "Unknown"

    def _gen_external_id(self, slot: dict) -> str:
        """
        Генерирует уникальный SKU в НОВОМ формате: cndk-{platform}-{method?}-{game_name}

        Примеры:
        - cndk-ps-p2-EA_Sports_FC_27
        - cndk-ps-p3-GTA_VI_Ultimate
        - cndk-sw-Zelda_Tears_of_the_Kingdom
        - cndk-xn-Halo_Infinite
        - cndk-pc-Cyberpunk_2077
        - cndk-ps4-Little_Nightmares_III   (только PS4)
        """
        axis = slot.get("axis_values", {})
        platform = axis.get("platform", "").lower()
        tier = axis.get("tier", "").lower()
        price_group = axis.get("price_group", "")

        # Маппинг платформ
        platform_map = {
            "psn": "ps",
            "nintendo": "sw",
            "xbox": "xn",
            "steam": "pc",
        }
        platform_code = platform_map.get(platform, platform)

        # Определяем метод для PlayStation (p2 или p3)
        method = ""
        if platform == "psn":
            method = "-p3" if tier == "premium" else "-p2"

        # PS4-only — отдельный случай
        if price_group == "ps4_only":
            platform_code = "ps4"
            method = ""  # для PS4 метод не указываем

        # Switch 2
        consoles = slot.get("product_variant_consoles", [])
        if platform == "nintendo" and "switch_2" in consoles and "switch" not in consoles:
            platform_code = "sw2"

        # Название игры: очищаем от спецсимволов, пробелы -> подчёркивания
        game_name = slot.get("product_name") or slot.get("product_variant_name") or "Unknown_Game"
        # Убираем всё кроме букв и цифр, пробелы заменяем на _
        game_name_clean = re.sub(r'[^A-Za-z0-9\s]', '', game_name)
        game_name_clean = re.sub(r'\s+', '_', game_name_clean.strip())

        return f"cndk-{platform_code}{method}-{game_name_clean}"

    def _build_offer_payload(self, slot: dict, external_id: str) -> dict:
        """
        Единый метод формирования payload для Яндекса.
        Включает все 14 доп. характеристик для рейтинга 90.
        Используется и в _create_listing, и в _update_listing.
        """
        axis = slot.get("axis_values", {})
        platform = axis.get("platform", "").lower()
        tier = axis.get("tier", "").lower()
        price_group = axis.get("price_group", "")
        presentation = slot.get("presentation") or {}

        # === ЗАГОЛОВОК ===
        raw_title = (presentation.get("title") or
                     slot.get("product_variant_name") or
                     slot.get("product_name") or
                     "Цифровая игра")
        title = self._normalize_title(raw_title)

        # === ОПИСАНИЕ ===
        raw_text = (presentation.get("text") or "").strip()
        description = raw_text if raw_text else "Цифровой ключ активации. Мгновенная доставка на email после оплаты."

        # === КАРТИНКИ ===
        pictures = [img["url"] for img in presentation.get("gallery", []) if img.get("url")]

        # === VENDOR ===
        vendor_map = {"psn": "PlayStation", "nintendo": "Nintendo", "xbox": "Xbox", "steam": "Steam"}
        vendor = vendor_map.get(platform, "Digital Distribution")

        # === ПЛАТФОРМА (для характеристик) ===
        platform_display_map = {
            "psn": "PlayStation",
            "nintendo": "Nintendo Switch",
            "xbox": "Xbox",
            "steam": "PC",
        }
        platform_display = platform_display_map.get(platform, "Unknown")

        # PS4-only
        if price_group == "ps4_only":
            platform_display = "PlayStation 4"

        # Switch 2
        consoles = slot.get("product_variant_consoles", [])
        if platform == "nintendo" and "switch_2" in consoles and "switch" not in consoles:
            platform_display = "Nintendo Switch 2"

        # === ЖАНР И СЕРИЯ ===
        product_name = slot.get("product_name") or slot.get("product_variant_name") or title
        series = product_name.split(":")[0].split(" – ")[0].split(" - ")[0].strip()
        genre = "Action"  # дефолт для игр

        # === ЛОКАЛИЗАЦИЯ ===
        has_ru = slot.get("has_russian_language", False)
        localization = "Русский" if has_ru else "Английский"

        # === ТИП ИЗДАНИЯ ===
        edition_type = "Premium Edition" if tier == "premium" else "Standard Edition"

        return {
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
                # 🔥 14 ДОПОЛНИТЕЛЬНЫХ ХАРАКТЕРИСТИК для рейтинга 90
                "parameters": [
                    {"name": "Жанр", "value": genre},
                    {"name": "Игровая серия", "value": series},
                    {"name": "Возрастное ограничение", "value": "18+"},
                    {"name": "Единиц в одной упаковке", "value": "1"},
                    {"name": "Количество упаковок", "value": "1"},
                    {"name": "Платформа", "value": platform_display},
                    {"name": "Вид поставки", "value": "Электронный ключ"},
                    {"name": "Локализация", "value": localization},
                    {"name": "Тип издания", "value": edition_type},
                    {"name": "Издание", "value": product_name},
                    {"name": "Сервис активации", "value": "Без сервиса активации"},
                    {"name": "Территория активации", "value": "Все страны"},
                    {"name": "Инструкция по активации", "value": "После оплаты вы получите письмо с кодом активации и подробной инструкцией на указанный email. Следуйте инструкции для получения игры."},
                    {"name": "Системные требования", "value": f"Требуется {platform_display}"},
                ]
            },
            "mapping": {"cardStatus": "NO_CARD_NEED_CONTENT"},
        }

    async def _create_listing(self, session: AsyncSession, channel_id: int, slot: dict) -> dict:
        slot_id = slot["id"]
        sellable_position_id = slot.get("sellable_position_id")
        target = slot.get("target", {})

        external_id = self._gen_external_id(slot)
        yandex_offer_mapping = self._build_offer_payload(slot, external_id)

        title = yandex_offer_mapping["offer"]["name"]
        description = yandex_offer_mapping["offer"]["description"]
        pictures = yandex_offer_mapping["offer"]["pictures"]

        logger.info(f"[CatalogSync] 🚀 Creating Yandex offer: {external_id}")
        logger.info(f"[CatalogSync] 📝 Title: '{title}' | Price: {target.get('amount')} {target.get('currency')}")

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

        # СОХРАНЕНИЕ В БД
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
        """Реальный апдейт в Яндексе: карточка + цена + остатки + ВСЕ 14 ХАРАКТЕРИСТИК"""
        slot_id = slot["id"]
        target = slot.get("target", {})

        # 🔥 ВАЖНО: для update берём external_id из БД (он уже был создан по новой формуле)
        external_id = existing_listing["external_id"]

        yandex_offer_mapping = self._build_offer_payload(slot, external_id)
        title = yandex_offer_mapping["offer"]["name"]
        description = yandex_offer_mapping["offer"]["description"]
        pictures = yandex_offer_mapping["offer"]["pictures"]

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
            logger.info(f"[YANDEX] ✅ Updated offer+price+stock+params {external_id}")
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

    async def _get_vendor(self, slot: dict) -> str:
        """Определяет vendor по платформе."""
        axis = slot.get("axis_values", {})
        platform = axis.get("platform", "other")
        vendor_map = {"psn": "PlayStation", "nintendo": "Nintendo", "xbox": "Xbox", "steam": "Steam"}
        return vendor_map.get(platform, "Digital Distribution")

    async def _get_title(self, slot: dict) -> str:
        """
        Берёт название из presentation.title (там уже есть 'PS4' или 'PS4/PS5').
        Fallback: product_variant_name.
        """
        presentation = slot.get("presentation") or {}
        title = presentation.get("title", "").strip()
        if title:
            return self._normalize_title(title)
        raw = slot.get("product_variant_name") or slot.get("product_name") or "Цифровая игра"
        return self._normalize_title(raw)

    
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
