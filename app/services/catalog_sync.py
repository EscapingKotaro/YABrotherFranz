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

from app.models.catalog import SyncState, CatalogItem, Listing, Group

logger = logging.getLogger(__name__)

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
        self._slot_group_ids = {}

    STOCK_COUNT = 100
    _ABBREV = {
        "EA","FC","PS","PS1","PS2","PS3","PS4","PS5","GTA","DLC","PC","XBOX",
        "VR","RPG","GOTY","HD","4K","8K","PLUS","PRO","ULTRA","ONLINE","I","II",
        "III","IV","V","VI","VII","VIII","IX","X","XI","XII","XIII",
    }
    _SMALL = {"of","the","and","a","an","for","to","in","on","or","at","by","de","la","du"}


    def _get_template_images(self) -> list[str]:
        """Возвращает список шаблонных картинок в зависимости от магазина."""
        # Берем первый (и единственный в этом контейнере) аккаунт из настроек
        account = settings.yandex_accounts[0]
        store_name = account.crm_marketplace_name.lower()
        
        # Если это systemseller / yanso
        if "system_yandex" in store_name or "yanso" in store_name:
            return [
                "https://avatars.mds.yandex.net/get-mpic/15420807/2a0000019c0a4049e887935fc6aa46734bbe/orig",
                "https://avatars.mds.yandex.net/get-mpic/16869486/2a0000019c0a4049e6533d251423e30edb5b/orig",
                "https://avatars.mds.yandex.net/get-mpic/16405360/2a0000019c0a4049e7ef2206738e0c7ea565/orig",
                "https://avatars.mds.yandex.net/get-mpic/17783160/2a0000019c0a4049e80c75c52aa2ff10c213/orig",
            ]
        else:
            # Дефолт для playtown / yabro
            return [
                "https://avatars.mds.yandex.net/get-mpic/19821547/2a0000019d289bba803e580eb2f401b3fa02/orig",
                "https://avatars.mds.yandex.net/get-mpic/20168606/2a0000019d289bbe83a6c3748d11822d7faf/orig",
                "https://avatars.mds.yandex.net/get-mpic/18110848/2a0000019d289bba7e6b7b204fdf959093e6/orig",
                "https://avatars.mds.yandex.net/get-mpic/20110431/2a0000019d289e82d8892c83ee818c2a69b7/orig",
            ]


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

    async def _is_already_uploaded(self, session: AsyncSession, external_id: str) -> bool:
        """Проверяет, есть ли товар уже в БД как published."""
        res = await session.execute(
            select(Listing.id).where(
                Listing.external_id == external_id,
                Listing.status == "published",
            ).limit(1)
        )
        return res.scalar_one_or_none() is not None

    def _format_title(self, raw_title: str) -> str:
        """Форматирует название: сокращает консоли и подгоняет длину под 60-120 символов."""
        title = self._normalize_title(raw_title)

        # Сокращения консолей
        replacements = [
            ("Playstation 4 / Playstation 5", "PS4 PS5"),
            ("PlayStation 4 / PlayStation 5", "PS4 PS5"),
            ("Playstation 4", "PS4"),
            ("PlayStation 4", "PS4"),
            ("Playstation 5", "PS5"),
            ("PlayStation 5", "PS5"),
            ("Nintendo Switch", "Switch"),
        ]
        for old, new in replacements:
            title = title.replace(old, new)

        # Подгонка длины 60-120 символов
        if len(title) > 120:
            title = title[:117].rsplit(" ", 1)[0] + "..."
        elif len(title) < 60:
            suffix = " | Цифровая версия"
            if len(title) + len(suffix) <= 120:
                title += suffix
            if len(title) < 60:
                suffix2 = " + Игра в подарок"
                if len(title) + len(suffix2) <= 120:
                    title += suffix2

        return title

    async def restore_stocks_to_100(self, session: AsyncSession) -> dict:
        logger.info("[CatalogSync] 🔍 Searching for items to restore stocks...")
        result = await session.execute(
            select(CatalogItem).where(CatalogItem.publish == True)
        )
        items = result.scalars().all()

        if not items:
            return {"restored": 0, "errors": 0}

        business_id = settings.yandex_accounts[0].business_id
        warehouse_id = await self._get_warehouse_id(business_id)

        stock_items = []
        restored_count = 0
        errors = 0

        for item in items:
            # Берем external_id из связанного Listing или генерируем, если есть shop_sku
            sku = getattr(item, "shop_sku", None) or getattr(item, "external_id", None)
            if not sku: continue

            stock_items.append({
                "sku": sku,
                "partnerWarehouseId": warehouse_id,
                "count": 100,
                "updatedAt": datetime.now(timezone.utc).isoformat()
            })

            if len(stock_items) >= 500:
                try:
                    await self.yandex_client.update_stocks(business_id=business_id, stock_items=stock_items)
                    restored_count += len(stock_items)
                    stock_items = []
                except Exception as e:
                    errors += len(stock_items)
                    stock_items = []

        if stock_items:
            try:
                await self.yandex_client.update_stocks(business_id=business_id, stock_items=stock_items)
                restored_count += len(stock_items)
            except Exception:
                errors += len(stock_items)

        return {"restored": restored_count, "errors": errors}

    async def _get_warehouse_id(self, business_id: str) -> int:
        if self._warehouse_id is not None:
            return self._warehouse_id
        try:
            resp = await self.yandex_client.get_warehouses(business_id)
            whs = resp.get("result", {}).get("warehouses", [])
            self._warehouse_id = whs[0]["id"] if whs else 1
        except Exception as e:
            self._warehouse_id = 1
        return self._warehouse_id

    async def initialize_module(self, session: AsyncSession) -> dict:
        logger.info("[CatalogSync] Initializing module...")
        me_response = await self.cndk_client.get_me()
        channels = me_response.get("channels", [])
        if not channels:
            return {"success": False, "error": "No channels"}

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
            }
            await self.cndk_client.put_executor_state(channel_id, executor_state)

        return {"success": True, "channels": [ch["id"] for ch in channels]}

    async def sync_channel(self, session: AsyncSession, channel_id: int) -> dict:
        import os
        # 🔥 по умолчанию True — поведение как сейчас, для теста выключаем через env
        self._skip_uploaded = os.getenv("SYNC_SKIP_UPLOADED", "1").lower() in ("1", "true", "yes")
        _max_items_env = os.getenv("SYNC_MAX_ITEMS", "")
        max_items = int(_max_items_env) if _max_items_env.isdigit() else None

        logger.info(
            f"[CatalogSync] 🚀 sync channel={channel_id} | "
            f"skip_uploaded={self._skip_uploaded} | max_items={max_items}"
        )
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

        while True:
            slots_response = await self.cndk_client.get_slots(
                channel_id=channel_id,
                cursor=cursor,
                wait=0,
                presentation=True,
                publishing_or_covered=True,
            )

            slots = slots_response.get("slots", [])
            total_scanned += len(slots)
            next_cursor = slots_response.get("next_cursor")

            for slot in slots:
                if max_items and total_published >= max_items:
                    break
                if not slot.get("publish", False):
                    total_skipped += 1; continue
                if slot.get("intent_reason") in BAD_INTENTS:
                    total_skipped += 1; continue
                if not slot.get("target"):
                    total_skipped += 1; continue

                try:
                    report = await self._process_slot(session, channel_id, slot)
                    if report and report["status"] == "published":
                        total_published += 1
                except Exception as e:
                    logger.error(f"[CatalogSync] ❌ Error processing slot {slot.get('id')}: {e}")
                    total_errors += 1
                    await session.rollback()

            if not next_cursor or (max_items and total_published >= max_items):
                break
            cursor = next_cursor

        sync_state.last_sync_at = datetime.now(timezone.utc)
        await session.commit()

        logger.info(f"[CatalogSync] ✅ Sync completed: scanned={total_scanned}, published={total_published}, skipped={total_skipped}, errors={total_errors}")
        return {"success": True, "scanned": total_scanned, "published": total_published, "skipped": total_skipped, "errors": total_errors}

    async def _process_slot(self, session: AsyncSession, channel_id: int, slot: dict) -> Optional[dict]:
        """Обработка одного слота с автоматической миграцией старого SKU на новый."""
        slot_id = slot["id"]
        withdraw = slot.get("withdraw", False)
        stale = slot.get("stale", False)
        reason = slot.get("reason")
        presentation = slot.get("presentation") or {}
        presentation_reason = presentation.get("reason")

        if stale and not withdraw:
            return None
            
        # CNDK присылает нам текущие привязки слота к карточкам
        listings = slot.get("listings", [])
        cndk_listing = next((l for l in listings if l.get("status") not in ["removed"]), None)

        if withdraw:
            if cndk_listing:
                return await self._withdraw_listing(session, channel_id, slot, cndk_listing)
            return None
            
        if reason or presentation_reason:
            return None

        # 1. Генерируем НОВЫЙ правильный SKU по новой формуле
        new_external_id = self._gen_external_id(slot)

        # 2. Проверяем, есть ли в нашей БД уже запись с этим НОВЫМ SKU
        db_listing_new = (await session.execute(
            select(Listing).where(Listing.external_id == new_external_id)
        )).scalar_one_or_none()

        if db_listing_new:
            # Уже существует с новым SKU, просто обновляем его
            return await self._update_listing(session, channel_id, slot, {"external_id": new_external_id})

        # 3. Если нового нет, проверяем, есть ли у этого слота СТАРЫЙ SKU в CNDK
        if cndk_listing and cndk_listing.get("external_id") and cndk_listing["external_id"] != new_external_id:
            old_external_id = cndk_listing["external_id"]
            logger.info(f"[CatalogSync] 🔄 SKU changed for slot {slot_id}: '{old_external_id}' -> '{new_external_id}'")
            
            # 🔥 Удаляем старый уродливый SKU из Яндекса
            try:
                await self.yandex_client.delete_offer_mappings(
                    business_id=settings.yandex_accounts[0].business_id,
                    offer_ids=[old_external_id]
                )
                logger.info(f"[YANDEX] ✅ Deleted old offer {old_external_id}")
            except Exception as e:
                logger.warning(f"[YANDEX] ⚠️ Failed to delete old offer {old_external_id}: {e}")
            
            # 🔥 Удаляем старую запись из нашей БД
            db_listing_old = (await session.execute(
                select(Listing).where(Listing.external_id == old_external_id)
            )).scalar_one_or_none()
            if db_listing_old:
                await session.delete(db_listing_old)
                await session.commit()

        # 4. Создаем новую карточку с правильным SKU
        return await self._create_listing(session, channel_id, slot)

    def _build_offer_params(self, slot: dict, title: str, vendor: str, external_id: str) -> dict:
        axis = slot.get("axis_values", {})
        platform = axis.get("platform", "").lower()
        tier = axis.get("tier", "").lower()
        price_group = axis.get("price_group", "")
        presentation = slot.get("presentation") or {}

        # === ОПИСАНИЕ (с заменой \n на <br> для форматирования) ===
        raw_text = (presentation.get("text") or "").strip()
        if raw_text:
            description = raw_text.replace("\n\n", "<br><br>").replace("\n", "<br>")
        else:
            description = "Цифровой ключ активации. Мгновенная доставка на email после оплаты."

        # === КАРТИНКИ (берем все до 30 штук, чтобы не терять инфографику) ===
        pictures = [img["url"] for img in presentation.get("gallery", []) if img.get("url")]

        # 🔥 Вставляем шаблонные картинки ПОСЛЕ ПЕРВОЙ (обложки)
        # Берем нужный набор картинок через новый метод
        template_images = self._get_template_images()
        if template_images and pictures:
            pictures = [pictures[0]] + template_images + pictures[1:]

        # Лимит Яндекса — 30 картинок
        pictures = pictures[:30]

        product_name = slot.get("product_name") or slot.get("product_variant_name") or title

        parameter_values = []
        parameter_values.append({"parameterId": 45130450, "valueId": 50208421})  # Жанр: экшн
        parameter_values.append({"parameterId": 45130731, "value": product_name[:100]}) # Серия
        parameter_values.append({"parameterId": 22393017, "valueId": 40466776})  # 16+
        parameter_values.append({"parameterId": 14805583, "value": "1"}) # Единиц в упаковке
        parameter_values.append({"parameterId": 33663230, "value": "1"}) # Кол-во упаковок

        platform_value_id = self._get_platform_value_id(platform, price_group, slot)
        if platform_value_id:
            parameter_values.append({"parameterId": 45128695, "valueId": platform_value_id})

        parameter_values.append({"parameterId": 37693330, "valueId": 39982970})  # Электронный ключ

        has_ru = slot.get("has_russian_language", False)
        if has_ru:
            parameter_values.append({"parameterId": 27142411, "valueId": 41823994})  # полностью на русском
        else:
            parameter_values.append({"parameterId": 27142411, "valueId": 28729028})  # английский

        parameter_values.append({"parameterId": 45132091, "valueId": 50219208})  # цифровое
        if tier == "premium":
            parameter_values.append({"parameterId": 45132091, "valueId": 50219210})  # коллекционное
        else:
            parameter_values.append({"parameterId": 45132091, "valueId": 50219212})  # стандартное

        parameter_values.append({"parameterId": 45130810, "value": external_id[:100]}) # Издание
        parameter_values.append({"parameterId": 37972050, "valueId": 50218425})  # без сервиса активации
        parameter_values.append({"parameterId": 37919810, "valueId": 39017223})  # все страны

        activation_text = (
            "После оплаты вам придет электронный код подтверждения на указанный email и ссылка на страницу для активации. "
            "После активации кода вы сможете установить игру на вашей консоли."
            "Для отдельных позиций может быть необходима ручная обработка - осуществляем техподдержку ежедневно, с 9:00 до 23:00 МСК."
        )
        parameter_values.append({"parameterId": 16382542, "value": activation_text})

        platform_display = self._get_platform_display(platform, price_group, slot)
        sys_req_text = f"Требуется {platform_display}. Наличие аккаунта в соответствующем магазине и подключения к интернету."
        parameter_values.append({"parameterId": 83913097, "value": sys_req_text})

        # Группа вариантов (ровно по 30 штук)
        # 15. Название группы вариантов (id: 200, TEXT)
        group_id = slot.get("_group_id", "default")
        parameter_values.append({"parameterId": 200, "value": f"grp-{group_id}"})

        return {
            "offer": {
                "offerId": external_id,
                "name": title[:256],
                "marketCategoryId": 70301474,
                "vendor": vendor,
                "description": description[:6000],
                "pictures": pictures[:30],  # 🔥 Отдаем до 30 картинок
                "downloadable": True,
                "type": "DEFAULT",
                "adult": False,
                "markingDeclared": False,
                "parameterValues": parameter_values,
            },
            "mapping": {"cardStatus": "NO_CARD_NEED_CONTENT"},
        }

    def _get_platform_value_id(self, platform: str, price_group: str, slot: dict) -> int:
        consoles = slot.get("product_variant_consoles", [])
        if platform == "psn":
            return 50197069 if price_group == "ps4_only" else 50197080
        elif platform == "nintendo":
            return 72552698 if ("switch_2" in consoles and "switch" not in consoles) else 50197065
        elif platform == "xbox":
            if "xbox_one" in consoles and "xbox_series" not in consoles: return 50197072
            elif "xbox_series" in consoles and "xbox_one" in consoles: return 50197084
            elif "xbox_series" in consoles: return 50303615
            else: return 50197084
        elif platform == "steam":
            return 50197066
        return None

    def _get_vendor_sync(self, slot: dict) -> str:
        platform = (slot.get("axis_values") or {}).get("platform", "other")
        return {"psn": "PlayStation", "nintendo": "Nintendo", "xbox": "Xbox", "steam": "Steam"}.get(platform, "Digital Distribution")

    def _get_platform_display(self, platform: str, price_group: str, slot: dict) -> str:
        consoles = slot.get("product_variant_consoles", [])
        if platform == "psn":
            return "PlayStation 4" if price_group == "ps4_only" else "PlayStation 4 / PlayStation 5"
        elif platform == "nintendo":
            return "Nintendo Switch 2" if ("switch_2" in consoles and "switch" not in consoles) else "Nintendo Switch"
        elif platform == "xbox":
            if "xbox_one" in consoles and "xbox_series" not in consoles: return "Xbox One"
            elif "xbox_series" in consoles and "xbox_one" in consoles: return "Xbox One / Xbox Series X|S"
            return "Xbox Series X|S"
        elif platform == "steam":
            return "PC (Steam)"
        return "Unknown"

    def _platform_family(self, slot: dict) -> str:
        platform = (slot.get("axis_values") or {}).get("platform", "other").lower()
        return {"psn": "ps", "nintendo": "sw", "xbox": "xn", "steam": "pc"}.get(platform, platform)

    def _gen_group_id(self, slot: dict) -> str:
        """Заглушка — реальный group_id берется из Listing.group_id при создании."""
        # Этот метод больше не используется для генерации, но оставим для совместимости
        return "default"

    def _gen_external_id(self, slot: dict) -> str:
        """
        Генерирует уникальный SKU: cndk-{console}-{method}-{game}-{edition}
        Edition добавляется только если отличается от базового названия игры.
        """
        axis = slot.get("axis_values", {})
        platform = axis.get("platform", "").lower()
        tier = axis.get("tier", "").lower()
        price_group = axis.get("price_group", "")
        consoles = slot.get("product_variant_consoles", [])

        # 1. Консоль
        if platform == "psn":
            platform_code = "ps4" if price_group == "ps4_only" else "ps5"
        elif platform == "nintendo":
            platform_code = "sw2" if ("switch_2" in consoles and "switch" not in consoles) else "sw"
        elif platform == "xbox":
            platform_code = "xn1" if ("xbox_one" in consoles and "xbox_series" not in consoles) else "xns"
        elif platform == "steam":
            platform_code = "pc"
        else:
            platform_code = platform

        # 2. Метод
        method = ""
        if platform == "psn":
            method = "-p3" if tier == "premium" else "-p2"
        elif platform in ("nintendo", "xbox"):
            method = "-prem" if tier == "premium" else "-norm"

        # 3. Название игры (база)
        game_name = slot.get("product_name") or "Unknown_Game"
        game_slug = re.sub(r'[^A-Za-z0-9\s]', '', game_name)
        game_slug = re.sub(r'\s+', '_', game_slug.strip())

        # 4. 🔥 Издание: берём "хвост" product_variant_name после product_name
        variant = slot.get("product_variant_name", "")
        base = slot.get("product_name", "")
        
        # Если вариант начинается с базы — отрезаем базу, остаётся только издание
        if variant and base and variant.lower().startswith(base.lower()):
            edition = variant[len(base):].strip(" :-_|")
        else:
            edition = variant
        
        # Чистим издание от спецсимволов
        edition_slug = ""
        if edition:
            edition_slug = re.sub(r'[^A-Za-z0-9\s]', '', edition)
            edition_slug = re.sub(r'\s+', '_', edition_slug.strip())
        
        # Собираем SKU
        if edition_slug and edition_slug.lower() != game_slug.lower():
            return f"cndk-{platform_code}{method}-{game_slug}-{edition_slug}"
        else:
            # Стандартное издание без суффикса — короткий SKU
            return f"cndk-{platform_code}{method}-{game_slug}"

    async def _create_listing(self, session: AsyncSession, channel_id: int, slot: dict) -> dict:
        slot_id = slot["id"]
        sellable_position_id = slot.get("sellable_position_id")
        target = slot.get("target", {})

        title = self._get_title(slot)
        external_id = self._gen_external_id(slot)

        # 🔥 СНАЧАЛА ищем/создаем группу и записываем в slot
        platform_family = self._platform_family(slot)
        result = await session.execute(
            select(Group).where(
                Group.platform_family == platform_family,
                Group.slot_count < 30
            ).order_by(Group.id).limit(1)
        )
        group = result.scalar_one_or_none()

        if not group:
            group = Group(platform_family=platform_family, slot_count=0)
            session.add(group)
            await session.flush()
            logger.info(f"[CatalogSync] 🆕 Created new group for {platform_family}: id={group.id}")

        slot["_group_id"] = group.id  # ← ЗАПИСЫВАЕМ ДО вызова _build_offer_params!
        group.slot_count += 1
        await session.flush()
        logger.info(f"[CatalogSync] 📦 Slot {slot_id} -> group {group.id} ({platform_family}, {group.slot_count}/30)")

        # 🔥 ТЕПЕРЬ вызываем _build_offer_params — он увидит правильный _group_id
        yandex_offer_mapping = self._build_offer_params(slot, title, self._get_vendor_sync(slot), external_id)

        description = yandex_offer_mapping["offer"]["description"]
        pictures = yandex_offer_mapping["offer"]["pictures"]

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

        # СОХРАНЕНИЕ В БД (без изменений)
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
            existing_listing.group_id = group.id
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
                group_id=group.id,
            ))
        await session.commit()

        return {
            "report_id": f"{external_id}:{datetime.now(timezone.utc).isoformat()}",
            "external_id": external_id, "status": "published",
            "covered": [slot_id], "price_sellable_position_id": sellable_position_id,
            "reported_price": target, "_updated": False,
        }

    async def _update_listing(self, session: AsyncSession, channel_id: int, slot: dict, db_listing: Listing) -> dict:
        """Реальный апдейт в Яндексе: карточка + цена + остатки + ВСЕ 14 ХАРАКТЕРИСТИК"""
        slot_id = slot["id"]
        target = slot.get("target", {})
        
        # Используем НОВЫЙ external_id, который уже записан в db_listing
        external_id = db_listing.external_id

        title = self._get_title(slot)
        vendor = self._get_vendor_sync(slot)
        yandex_offer_mapping = self._build_offer_params(slot, title, vendor, external_id)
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

        # Обновляем поля в БД
        db_listing.price_sellable_position_id = slot.get("sellable_position_id")
        db_listing.reported_price_amount = target.get("amount")
        db_listing.reported_price_currency = target.get("currency")
        db_listing.presentation_title = title
        db_listing.presentation_text = description
        db_listing.presentation_images = pictures
        db_listing.consecutive_error_count = 0
        
        await session.commit()

        return {
            "report_id": f"{external_id}:{datetime.now(timezone.utc).isoformat()}",
            "external_id": external_id, "status": "published",
            "covered": [slot_id],
            "price_sellable_position_id": slot.get("sellable_position_id"),
            "reported_price": target, "_updated": True,
        }
    def _get_title(self, slot: dict) -> str:
        presentation = slot.get("presentation") or {}
        title = presentation.get("title", "").strip()
        if not title:
            title = slot.get("product_variant_name") or slot.get("product_name") or "Цифровая игра"
        return self._format_title(title)

    async def _withdraw_listing(self, session: AsyncSession, channel_id: int, slot: dict, existing_listing: dict) -> dict:
        external_id = existing_listing["external_id"]
        result = await session.execute(select(Listing).where(Listing.external_id == external_id))
        listing = result.scalar_one_or_none()
        if listing:
            listing.status = "removed"
            await session.commit()
        return {"report_id": f"{external_id}:{datetime.now(timezone.utc).isoformat()}", "external_id": external_id, "status": "removed", "covered": existing_listing.get("covered_channel_slot_ids", [])}

    async def process_removal_requests(self, session: AsyncSession, channel_id: int) -> dict:
        return {"success": True, "processed": 0}
