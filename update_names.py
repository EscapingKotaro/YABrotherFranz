#!/usr/bin/env python3
"""
Массовое обновление имен товаров:
1. Проходит по каталогу CNDK (Амана)
2. Находит соответствующие Listing в БД по channel_slot_id
3. Обновляет presentation_title в БД
4. Отправляет новые имена в Яндекс Маркет
"""
import sys
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import asyncio
import re
import requests
from app.database import async_session_factory
from app.models.catalog import Listing
from app.services.clients.factory import get_yandex_client
from app.config import settings
from sqlalchemy import select


LOCAL_API_URL = os.getenv(
    "LOCAL_API_URL",
    "http://127.0.0.1:8090/api/sync/cndk-slots"  # дефолт для хоста (find_games.py)
)
CHANNEL_ID = 15


def normalize_title(raw: str) -> str:
    """Нормализация заголовка (EA SPORTS FC -> EA Sports FC)"""
    if not raw:
        return raw
    
    abbrev = {
        "EA", "FC", "PS", "PS1", "PS2", "PS3", "PS4", "PS5", "GTA", "DLC", "PC", "XBOX",
        "VR", "RPG", "GOTY", "HD", "4K", "8K", "PLUS", "PRO", "ULTRA", "ONLINE",
        "I", "II", "III", "IV", "V", "VI", "VII", "VIII", "IX", "X", "XI", "XII", "XIII",
    }
    small = {"of", "the", "and", "a", "an", "for", "to", "in", "on", "or", "at", "by", "de", "la", "du"}
    
    out = []
    for i, word in enumerate(raw.split(" ")):
        core = re.sub(r"[^A-Za-z0-9]", "", word)
        if not core:
            out.append(word)
            continue
        cu = core.upper()
        if cu in abbrev:
            new = cu
        elif i > 0 and cu in small:
            new = core.lower()
        else:
            new = core.capitalize()
        out.append(word.replace(core, new))
    return " ".join(out)


async def update_all_names():
    client = get_yandex_client()
    business_id = settings.yandex_accounts[0].business_id
    
    print("📊 Загрузка Listings из БД...")
    
    async with async_session_factory() as session:
        result = await session.execute(
            select(Listing).where(Listing.status == "published")
        )
        listings = result.scalars().all()
        
        # Строим маппинг: channel_slot_id -> Listing
        # covered_channel_slot_ids — это JSON массив
        slot_to_listing = {}
        for listing in listings:
            slot_ids = listing.covered_channel_slot_ids or []
            for slot_id in slot_ids:
                slot_to_listing[str(slot_id)] = listing
        
        print(f"📦 Найдено {len(listings)} Listings, маппинг по {len(slot_to_listing)} slot_id\n")
    
    # Идем по каталогу CNDK
    cursor = None
    page = 0
    total_updated_db = 0
    total_sent_yandex = 0
    total_errors = 0
    batch_for_yandex = []
    
    print("🔄 Проход по каталогу CNDK...")
    
    while True:
        page += 1
        params = {"channel_id": CHANNEL_ID, "limit": 100, "publishing_or_covered": True}
        if cursor:
            params["cursor"] = cursor
        
        try:
            resp = requests.get(LOCAL_API_URL, params=params, timeout=30)
            resp.raise_for_status()
            data = resp.json()
        except Exception as e:
            print(f"❌ Ошибка запроса к CNDK: {e}")
            break
        
        if not data.get("success"):
            print(f"❌ API ошибка: {data}")
            break
        
        slots = data.get("slots", [])
        
        for slot in slots:
            slot_id = str(slot.get("id"))
            
            if slot_id not in slot_to_listing:
                continue
            
            listing = slot_to_listing[slot_id]
            
            # Берем новое имя из CNDK
            presentation = slot.get("presentation") or {}
            new_title = presentation.get("title", "").strip()
            
            if not new_title:
                new_title = slot.get("product_variant_name") or slot.get("product_name") or "Цифровая игра"
            
            # Нормализуем
            new_title = normalize_title(new_title)
            
            # Обновляем в БД
            async with async_session_factory() as session:
                db_listing = await session.get(Listing, listing.id)
                if db_listing:
                    db_listing.presentation_title = new_title
                    await session.commit()
                    total_updated_db += 1
            
            # Добавляем в batch для Яндекса
            batch_for_yandex.append({
                "offer": {
                    "offerId": listing.external_id,
                    "name": new_title[:256],
                    "marketCategoryId": 70299218,
                    "category": "Видеоигры", ###########!!!!!!!!!!!!!!!!!!!!!!! НЕ ИСПОЛЬЗУЙ ЭТОТ СКРИПТ
                },
                "mapping": {"cardStatus": "NO_CARD_NEED_CONTENT"},
            })
            
            # Отправляем пакетами по 500
            if len(batch_for_yandex) >= 500:
                try:
                    await client.update_offer_mappings(business_id, batch_for_yandex)
                    total_sent_yandex += len(batch_for_yandex)
                    print(f"✅ Отправлено в Яндекс: {total_sent_yandex} (обновлено в БД: {total_updated_db})")
                    batch_for_yandex = []
                except Exception as e:
                    total_errors += len(batch_for_yandex)
                    print(f"❌ Ошибка отправки в Яндекс: {e}")
                    batch_for_yandex = []
        
        if page % 10 == 0:
            print(f"  Страница {page}, обработано слотов: {len(slots) * page}, обновлено в БД: {total_updated_db}")
        
        next_cursor = data.get("next_cursor")
        if not next_cursor:
            break
        if cursor == next_cursor:
            break
        cursor = next_cursor
    
    # Отправляем последний batch
    if batch_for_yandex:
        try:
            await client.update_offer_mappings(business_id, batch_for_yandex)
            total_sent_yandex += len(batch_for_yandex)
            print(f"✅ Отправлено в Яндекс: {total_sent_yandex} (финальный batch)")
        except Exception as e:
            total_errors += len(batch_for_yandex)
            print(f"❌ Ошибка финального batch: {e}")
    
    print(f"\n{'='*60}")
    print(f"🏁 Готово!")
    print(f"   Обновлено в БД: {total_updated_db}")
    print(f"   Отправлено в Яндекс: {total_sent_yandex}")
    print(f"   Ошибок: {total_errors}")
    print(f"{'='*60}")


if __name__ == "__main__":
    asyncio.run(update_all_names())