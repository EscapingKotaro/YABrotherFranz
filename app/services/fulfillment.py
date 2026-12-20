# app/services/fulfillment.py
import logging
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select

from app.models.order import Order
from app.schemas.yandex_webhook import OrderWebhookDTO
from app.services.clients.factory import get_code_api_client, get_yandex_client
from app.config import settings

import re

_SERVICE_PHRASES = re.compile(r'(\+\s*)?игра\s+в\s+подарок|-?\s*цифровая\s+версия', re.IGNORECASE)
_LEADING_IGRA = re.compile(r'^\s*игра\s+', re.IGNORECASE)
_TRAILING_PLATFORM = re.compile(
    r'[\s\-–—|/]*(PS\s*[45](?:\s*/\s*[45])?|PS4\s*/\s*PS5|PS5\s*/\s*PS4|PlayStation|'
    r'Nintendo\s+Switch|Switch|Xbox(?:\s+Series\s+[SX]|\s+One)?)\s*$',
    re.IGNORECASE
)

def clean_game_name(raw):
    """'Игра Title | PS5 - цифровая версия | + Игра в подарок' -> 'Title'."""
    if not raw:
        return raw
    name = str(raw).split('|', 1)[0]          # 1) отрезаем служебный хвост после первого |
    name = _SERVICE_PHRASES.sub(' ', name)    # 2) «+ Игра в подарок», «- цифровая версия»
    name = _LEADING_IGRA.sub('', name)        # 3) ведущее служебное «Игра»
    prev = None
    while prev != name:                       # 4) платформенный токен ТОЛЬКО в конце
        prev = name
        name = _TRAILING_PLATFORM.sub('', name)
    name = re.sub(r'\s+', ' ', name).strip(' \t-–—|+/')
    return name or str(raw).strip()           # защита от пустого результата

logger = logging.getLogger(__name__)


class FulfillmentService:
    """
    Сервис обработки заказов: проверка склада -> выпуск кода -> доставка в Яндекс.
    """
    
    def __init__(self):
        self.code_client = get_code_api_client()
        self.yandex_client = get_yandex_client()
    
    async def deliver_order(
        self,
        session: AsyncSession,
        order_id: str,
        campaign_id: str,
    ) -> dict:
        """
        Полный цикл выдачи заказа.
        
        Args:
            session: Сессия БД
            order_id: ID заказа Яндекса
            campaign_id: ID кампании (для выбора аккаунта)
        
        Returns:
            {"success": bool, "code": str | None, "error": str | None}
        """
        
        # 1. Загружаем заказ из БД (должен быть создан при приеме вебхука)
        result = await session.execute(
            select(Order).where(Order.order_id == order_id)
        )
        order = result.scalar_one_or_none()
        
        if not order:
            logger.error(f"[Fulfillment] Order {order_id} not found in DB")
            return {"success": False, "error": "Order not found"}
        
        if order.status == "DELIVERED":
            logger.info(f"[Fulfillment] Order {order_id} already delivered")
            return {"success": True, "status": "already_delivered"}
        
        # Проверяем дедлайн (30 минут по доке Яндекса)
        if order.created_at:
            now_utc = datetime.now(timezone.utc)
            created_at_utc = order.created_at
            
            # Если время из БД вдруг без часового пояса, делаем его UTC
            if created_at_utc.tzinfo is None:
                created_at_utc = created_at_utc.replace(tzinfo=timezone.utc)
            
            if (now_utc - created_at_utc) > timedelta(minutes=25):
                logger.warning(f"[Fulfillment] ⚠️ Order {order_id} is close to deadline!")
        
        try:
            # 2. Извлекаем данные товара из заказа
            items_data = order.items_data or []
            if not items_data:
                raise ValueError("No items in order data")
            
            # Берем первый товар (обычно один цифровой товар в заказе)
            item = items_data[0]
            offer_id = item.get("offerId")       # Наш SKU (cndk-...)
            yandex_item_id = item.get("id")      # Integer ID товара в заказе (критично!)
            offer_name = item.get("offerName", "Неизвестная игра") # Название из Яндекс
            # Пытаемся найти точное название в нашем локальном каталоге
            game_name = await self._get_game_name_by_offer_id(session, offer_id)

            # 🔥 FALLBACK: Если в каталоге не нашли, берем название прямо из заказа Яндекса!
            if not game_name:
                game_name = offer_name
                logger.warning(f"[Fulfillment] ⚠️ Catalog item not found for {offer_id}. Fallback to offerName: '{game_name}'")
            platform, method = self._parse_platform_and_method(offer_id, game_name)

            clean_name = clean_game_name(game_name)   # <-- чистим для API
            if clean_name != game_name:
                logger.info(f"[Fulfillment] game_name cleaned: '{game_name}' -> '{clean_name}'")

            logger.info(f"[Fulfillment] Processing item: game='{clean_name}', platform={platform}, method={method}")

            # 3. Проверка доступности (CanActivate)
            can_activate_resp = await self.code_client.can_activate(
                game_name=clean_name,
                platform=platform,
                method=method,
            )
            
         #   if not can_activate_resp.get("canActivate"):
           #     reason = can_activate_resp.get("reason", "unknown")
           #     logger.error(f"[Fulfillment] Cannot activate: {reason}")
                # Статус MANUAL_PENDING будет обработан в воркере через DLQ/алерт
        #        raise Exception(f"No stock available: {reason}")
            
            # 4. Выпуск кода (Issue)
            issue_resp = await self.code_client.issue_code(
                marketplace="Yandex",
                platform=platform,
                game_name=clean_name,
                task_number=order_id, # Идемпотентность!
                method=method,
                source_system_name="YandexMarketClient",
            )
            
            generated_code = issue_resp["code"]["code"]
            logger.info(f"[Fulfillment] Code issued: {generated_code}")
            
            # 5. Формируем payload для Яндекса
            slip_text = self._generate_slip_text(generated_code,campaign_id)
            activate_till = (datetime.now() + timedelta(days=14)).strftime('%Y-%m-%d')
            
            yandex_items = [{
                "id": yandex_item_id, # Integer!
                "codes": [generated_code],
                "slip": slip_text,
                "activate_till": activate_till
            }]
            
            # 6. Доставка в Яндекс
            await self.yandex_client.deliver_digital_goods(
                campaign_id=campaign_id,
                order_id=order_id,
                items=yandex_items,
            )
            
            # 7. Обновляем статус в БД
            order.status = "DELIVERED"
            order.code_value = generated_code
            order.delivered_at = datetime.now(timezone.utc)  # 🔥 ИСПРАВЛЕНО
            await session.commit()
            
            logger.info(f"[Fulfillment] ✅ Order {order_id} successfully delivered with code {generated_code}")
            
            return {"success": True, "code": generated_code}
            
        except Exception as e:
            logger.error(f"[Fulfillment] ❌ Error delivering order {order_id}: {e}")
            order.status = "FAILED_FULFILLMENT"
            await session.commit()
            raise e
    
    def _parse_platform_and_method(self, offer_id: str, game_name: str = "") -> tuple[str, str]:
        """
        Парсит platform и method из нового формата SKU.
        
        Форматы:
        - PlayStation: cndk-ps4-p2-GameName, cndk-ps5-p3-GameName
        - Nintendo:    cndk-sw-norm-GameName, cndk-sw2-prem-GameName
        - Xbox:        cndk-xn1-norm-GameName, cndk-xns-prem-GameName
        - PC:          cndk-pc-norm-GameName
        """
        offer_lower = offer_id.lower()
        name_lower = game_name.lower()
        
        # === ПЛАТФОРМА ===
        if offer_lower.startswith("cndk-ps4-") or offer_lower.startswith("cndk-ps5-"):
            platform = "PlayStation"
        elif offer_lower.startswith("cndk-sw-") or offer_lower.startswith("cndk-sw2-"):
            platform = "Nintendo"
        elif offer_lower.startswith("cndk-xn1-") or offer_lower.startswith("cndk-xns-"):
            platform = "Xbox"
        elif offer_lower.startswith("cndk-pc-"):
            platform = "Other"
        else:
            # Фолбэк: старый формат или неизвестный
            if "ps" in offer_lower or "playstation" in offer_lower:
                platform = "PlayStation"
            elif "switch" in offer_lower or "nintendo" in offer_lower:
                platform = "Nintendo"
            elif "xbox" in offer_lower:
                platform = "Xbox"
            elif "steam" in offer_lower or "pc" in offer_lower:
                platform = "Other"
            else:
                # Фолбэк по названию игры
                if "nintendo" in name_lower or "switch" in name_lower:
                    platform = "Nintendo"
                elif "playstation" in name_lower or "ps4" in name_lower or "ps5" in name_lower:
                    platform = "PlayStation"
                elif "xbox" in name_lower:
                    platform = "Xbox"
                else:
                    platform = "Other"
        
        # === МЕТОД ===
        # Ищем паттерн -p2, -p3, -prem, -norm в артикуле
        import re
        method_match = re.search(r'-(p2|p3|prem|norm)-', offer_lower)
        
        if method_match:
            method_code = method_match.group(1)
            if platform == "PlayStation":
                method = "P3" if method_code == "p3" else "P2"
            else:
                method = "Prem" if method_code == "prem" else "Normal"
        else:
            # Фолбэк для старых SKU без метода
            if platform == "PlayStation":
                method = "P3" if "prem" in offer_lower or "premium" in offer_lower else "P2"
            elif platform == "Nintendo":
                method = "Prem" if "prem" in offer_lower or "premium" in offer_lower else "Normal"
            elif platform == "Xbox":
                method = "Prem" if "prem" in offer_lower or "premium" in offer_lower else "Normal"
            else:
                method = "Normal"
        
        return platform, method
    
    async def _get_game_name_by_offer_id(self, session: AsyncSession, offer_id: str) -> Optional[str]:
        """
        Ищем название игры по нашему SKU в локальной тени каталога.
        """
        from app.models.catalog import CatalogItem
        
        # Offer ID обычно содержит sellable_position_id или product_variant_id
        # Упрощенный поиск: ищем в presentation_title
        result = await session.execute(
            select(CatalogItem).where(CatalogItem.presentation_title.contains(offer_id))
        )
        item = result.scalar_one_or_none()
        
        if item:
            return item.product_name
            
        # Если не нашли, можно попробовать распарсить ID из строки
        # Но лучше хранить маппинг offer_id -> game_name в отдельной таблице
        return None
    
    def _generate_slip_text(self, code: str, campaign_id: str) -> str:
        """
        Генерирует HTML-инструкцию для письма Яндекса.
        Ссылка захардкожена в зависимости от campaign_id.
        """
        cid = str(campaign_id)
        
       
        if cid == "148878241":  
            portal_url = "https://ya.playtown.su/"
        elif cid == "148926765":  
            portal_url = "https://systemseller.net/" 
        else:
            portal_url = "https://systemseller.net/"
        
        return f"""
        <p>Спасибо за покупку!</p>
        <p>Ваш код активации: <b>{code}</b></p>
        <p>Для получения игры перейдите на страницу: <a href="{portal_url}">{portal_url}</a> и следуйте инструкции.</p>
        <br>
        <p>
        Столкнулись с проблемой? Напишите нам через чат с продавцом, и мы поможем. Отвечаем ежедневно, с 9:00 до 23:00 МСК
        </p>
        """
