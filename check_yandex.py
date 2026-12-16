#!/usr/bin/env python3
"""
Трехсторонняя проверка: Аман ↔ БД ↔ Яндекс

Режимы:
  python3 check_yandex.py status    — статистика по всем трем источникам
  python3 check_yandex.py diff      — расхождения БД ↔ Яндекс
  python3 check_yandex.py aman      — какие слоты Амана НЕ в БД
  python3 check_yandex.py full      — всё сразу
  python3 check_yandex.py search <имя> — поиск игры во всех трех источниках
"""
import sys
import os
import asyncio
import requests

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import select, func
from app.database import async_session_factory
from app.models.catalog import Listing, CatalogItem
from app.services.clients.factory import get_yandex_client
from app.config import settings

OUR_PREFIX = "cndk-"
LOCAL_API_URL = os.getenv(
    "AMAN_API_URL",
    "http://host.docker.internal:8090/api/sync/cndk-slots"
)
CHANNEL_ID = 15

BAD_INTENTS = {
    "filtered_out", "no_price", "variant_disabled", "variant_hidden",
    "product_disabled", "not_publishable", "delisted_confirmed"
}


# ============================================================================
# ПОЛУЧЕНИЕ ДАННЫХ ИЗ ТРЕХ ИСТОЧНИКОВ
# ============================================================================

async def get_aman_slots() -> list:
    """Получить все готовые слоты из Амана."""
    slots = []
    cursor = None
    page = 0
    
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
            print(f"❌ Ошибка запроса к Аману (стр. {page}): {e}")
            break
        
        if not data.get("success"):
            break
        
        page_slots = data.get("slots", [])
        for slot in page_slots:
            if not slot.get("publish", False):
                continue
            if slot.get("intent_reason") in BAD_INTENTS:
                continue
            if not slot.get("target"):
                continue
            slots.append(slot)
        
        if page % 10 == 0:
            print(f"  Аман стр. {page}: найдено {len(slots)} готовых слотов...", flush=True)
        
        cursor = data.get("next_cursor")
        if not cursor:
            break
    
    return slots


async def get_db_listings() -> dict:
    """Получить все listings из БД в виде {external_id: listing_data}."""
    async with async_session_factory() as session:
        res = await session.execute(
            select(
                Listing.external_id,
                Listing.status,
                Listing.channel_id,
                Listing.group_id,
                Listing.presentation_title,
            ).where(Listing.external_id.isnot(None))
        )
        return {
            row[0]: {
                "status": row[1],
                "channel_id": row[2],
                "group_id": row[3],
                "title": row[4],
            }
            for row in res.all()
        }


async def get_yandex_skus(business_id: str) -> set:
    """Получить все наши SKU из Яндекса."""
    client = get_yandex_client()
    all_skus = set()
    page_token = None
    page = 0

    while True:
        page += 1
        try:
            resp = await client.get_offer_mappings(
                business_id=business_id,
                limit=200,
                page_token=page_token,
            )
        except Exception as e:
            print(f"❌ Ошибка запроса к Яндексу (стр. {page}): {e}")
            break

        result = resp.get("result", {})
        mappings = result.get("offerMappings", [])

        for m in mappings:
            oid = m.get("offer", {}).get("offerId", "")
            if oid.startswith(OUR_PREFIX):
                all_skus.add(oid)

        paging = result.get("paging", {})
        page_token = paging.get("nextPageToken")

        if page % 10 == 0:
            print(f"  Яндекс стр. {page}: всего наших SKU {len(all_skus)}...", flush=True)

        if not page_token:
            break

    return all_skus


def slot_to_expected_sku(slot: dict) -> str:
    """Генерирует ожидаемый SKU для слота Амана (та же логика что в catalog_sync)."""
    import re
    axis = slot.get("axis_values", {})
    platform = axis.get("platform", "").lower()
    tier = axis.get("tier", "").lower()
    price_group = axis.get("price_group", "")
    consoles = slot.get("product_variant_consoles", [])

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

    method = ""
    if platform == "psn":
        method = "-p3" if tier == "premium" else "-p2"
    elif platform in ("nintendo", "xbox"):
        method = "-prem" if tier == "premium" else "-norm"

    game_name = slot.get("product_name") or slot.get("product_variant_name") or "Unknown_Game"
    game_slug = re.sub(r'[^A-Za-z0-9\s]', '', game_name)
    game_slug = re.sub(r'\s+', '_', game_slug.strip())

    # Издание
    variant = slot.get("product_variant_name", "")
    base = slot.get("product_name", "")
    edition = ""
    if variant and base and variant.lower().startswith(base.lower()):
        edition = variant[len(base):].strip(" :-_|")
    else:
        edition = variant
    
    edition_slug = ""
    if edition:
        edition_slug = re.sub(r'[^A-Za-z0-9\s]', '', edition)
        edition_slug = re.sub(r'\s+', '_', edition_slug.strip())

    if edition_slug and edition_slug.lower() != game_slug.lower():
        return f"cndk-{platform_code}{method}-{game_slug}-{edition_slug}"
    else:
        return f"cndk-{platform_code}{method}-{game_slug}"


# ============================================================================
# РЕЖИМЫ
# ============================================================================

async def cmd_status():
    print("=" * 70)
    print("📊 СТАТИСТИКА ПО ТРЕМ ИСТОЧНИКАМ")
    print("=" * 70)

    # БД
    async with async_session_factory() as session:
        total_listings = (await session.execute(select(func.count(Listing.id)))).scalar() or 0
        published = (await session.execute(
            select(func.count(Listing.id)).where(Listing.status == "published")
        )).scalar() or 0
        with_group = (await session.execute(
            select(func.count(Listing.id)).where(Listing.group_id.isnot(None))
        )).scalar() or 0
        items_total = (await session.execute(select(func.count(CatalogItem.id)))).scalar() or 0

    print(f"\n📦 БД:")
    print(f"   Listings всего:          {total_listings}")
    print(f"   Published:               {published}")
    print(f"   С группой:               {with_group}")
    print(f"   CatalogItem всего:       {items_total}")

    # Аман
    print(f"\n⏳ Загружаю каталог Амана...")
    aman_slots = await get_aman_slots()
    print(f"📡 Аман (готовых слотов):   {len(aman_slots)}")

    # Яндекс
    business_id = settings.yandex_accounts[0].business_id
    print(f"\n⏳ Загружаю каталог Яндекса...")
    ya_skus = await get_yandex_skus(business_id)
    print(f"🟡 Яндекс (наших SKU):      {len(ya_skus)}")

    # Сравнение
    aman_skus = {slot_to_expected_sku(s) for s in aman_slots}
    db_listings = await get_db_listings()
    db_skus = {k for k, v in db_listings.items() if v["status"] == "published"}

    print(f"\n{'='*70}")
    print("🔍 СРАВНЕНИЕ")
    print(f"{'='*70}")
    print(f"   Аман → БД:    {len(aman_skus & db_skus)} совпало, {len(aman_skus - db_skus)} не в БД")
    print(f"   БД → Яндекс:  {len(db_skus & ya_skus)} совпало, {len(db_skus - ya_skus)} не в Яндексе")
    print(f"   Аман → Яндекс: {len(aman_skus & ya_skus)} совпало, {len(aman_skus - ya_skus)} не в Яндексе")


async def cmd_diff():
    print("=" * 70)
    print("🔍 РАСХОЖДЕНИЯ БД ↔ ЯНДЕКС")
    print("=" * 70)

    business_id = settings.yandex_accounts[0].business_id
    db_listings = await get_db_listings()
    db_skus = {k for k, v in db_listings.items() if v["status"] == "published"}

    print(f"\n⏳ Загружаю каталог Яндекса...")
    ya_skus = await get_yandex_skus(business_id)

    only_in_db = db_skus - ya_skus
    only_in_ya = ya_skus - db_skus

    print(f"\n📦 В БД (published): {len(db_skus)}")
    print(f"📦 В Яндексе:        {len(ya_skus)}")
    print(f"\n{'='*70}")
    print(f"📊 РАСХОЖДЕНИЯ")
    print(f"{'='*70}")
    print(f"  ✅ В обоих:        {len(db_skus & ya_skus)}")
    print(f"  ⚠️  Только в БД:   {len(only_in_db)}  (не дошли до Яндекса)")
    print(f"  ⚠️  Только в Яндексе: {len(only_in_ya)}  (старые/мусорные)")

    if only_in_db:
        print(f"\n🔴 Только в БД (первые 20):")
        for sku in sorted(only_in_db)[:20]:
            title = db_listings.get(sku, {}).get("title", "")
            print(f"   • {sku}")
            if title:
                print(f"     └─ {title[:80]}")
        if len(only_in_db) > 20:
            print(f"   ... и ещё {len(only_in_db) - 20}")

    if only_in_ya:
        print(f"\n🟡 Только в Яндексе (первые 20):")
        for sku in sorted(only_in_ya)[:20]:
            print(f"   • {sku}")
        if len(only_in_ya) > 20:
            print(f"   ... и ещё {len(only_in_ya) - 20}")


async def cmd_aman():
    print("=" * 70)
    print("🔍 СЛОТЫ АМАНА, КОТОРЫХ НЕТ В БД")
    print("=" * 70)

    print(f"\n⏳ Загружаю каталог Амана...")
    aman_slots = await get_aman_slots()
    print(f"📡 Аман: {len(aman_slots)} готовых слотов")

    db_listings = await get_db_listings()
    db_skus = {k for k, v in db_listings.items() if v["status"] == "published"}

    missing = []
    for slot in aman_slots:
        expected_sku = slot_to_expected_sku(slot)
        if expected_sku not in db_skus:
            missing.append((slot, expected_sku))

    print(f"\n{'='*70}")
    print(f"❌ НЕ ПОПАЛИ В БД: {len(missing)} слотов")
    print(f"{'='*70}")

    if missing:
        for slot, sku in missing[:30]:
            axis = slot.get("axis_values", {})
            target = slot.get("target", {})
            print(f"\n   📦 id={slot.get('id')} | spid={slot.get('sellable_position_id')}")
            print(f"   🎮 {slot.get('product_name')} | {slot.get('product_variant_name')}")
            print(f"   🎯 {axis.get('platform')} | {axis.get('tier')} | price_group={axis.get('price_group')}")
            print(f"   💰 {target.get('amount')} {target.get('currency')}")
            print(f"   🔑 Ожидаемый SKU: {sku}")
            print(f"   ⚠️  Причина: {'SKU не найден в БД'}")
        
        if len(missing) > 30:
            print(f"\n   ... и ещё {len(missing) - 30}")
    else:
        print("\n✅ Все слоты Амана есть в БД!")


async def cmd_search(query: str):
    print("=" * 70)
    print(f"🔍 ПОИСК: '{query}'")
    print("=" * 70)

    search_terms = [q.lower() for q in query.split(",")]

    # Аман
    print(f"\n⏳ Ищу в Амане...")
    aman_slots = await get_aman_slots()
    aman_found = [
        s for s in aman_slots
        if any(t in (s.get("product_name") or "").lower() or t in (s.get("product_variant_name") or "").lower()
               for t in search_terms)
    ]
    print(f"📡 Аман: найдено {len(aman_found)}")

    # БД
    db_listings = await get_db_listings()
    db_found = {
        sku: data for sku, data in db_listings.items()
        if any(t in sku.lower() or t in (data.get("title") or "").lower() for t in search_terms)
    }
    print(f"📦 БД: найдено {len(db_found)}")

    # Яндекс
    business_id = settings.yandex_accounts[0].business_id
    print(f"\n⏳ Ищу в Яндексе...")
    ya_skus = await get_yandex_skus(business_id)
    ya_found = {sku for sku in ya_skus if any(t in sku.lower() for t in search_terms)}
    print(f"🟡 Яндекс: найдено {len(ya_found)}")

    # Вывод
    print(f"\n{'='*70}")
    print("📋 РЕЗУЛЬТАТЫ")
    print(f"{'='*70}")

    for slot in aman_found[:10]:
        expected_sku = slot_to_expected_sku(slot)
        in_db = expected_sku in db_listings
        in_ya = expected_sku in ya_skus
        
        status_db = "✅" if in_db else "❌"
        status_ya = "✅" if in_ya else "❌"
        
        print(f"\n   🎮 {slot.get('product_name')} | {slot.get('product_variant_name')}")
        print(f"   🔑 SKU: {expected_sku}")
        print(f"   📦 БД: {status_db}  |  🟡 Яндекс: {status_ya}")
        
        if not in_db:
            print(f"   ⚠️  Проблема: нет в БД!")
        elif not in_ya:
            print(f"   ⚠️  Проблема: есть в БД, но нет в Яндексе!")

    if len(aman_found) > 10:
        print(f"\n   ... и ещё {len(aman_found) - 10}")


async def main():
    if len(sys.argv) < 2:
        print("Использование:")
        print("  python3 check_yandex.py status          — статистика")
        print("  python3 check_yandex.py diff            — расхождения БД ↔ Яндекс")
        print("  python3 check_yandex.py aman            — слоты Амана не в БД")
        print("  python3 check_yandex.py search <имя>    — поиск игры")
        print("  python3 check_yandex.py full            — всё сразу")
        sys.exit(1)

    mode = sys.argv[1].lower()

    if mode == "status":
        await cmd_status()
    elif mode == "diff":
        await cmd_diff()
    elif mode == "aman":
        await cmd_aman()
    elif mode == "search":
        if len(sys.argv) < 3:
            print("❌ Укажи запрос: python3 check_yandex.py search gta")
            sys.exit(1)
        await cmd_search(" ".join(sys.argv[2:]))
    elif mode == "full":
        await cmd_status()
        print("\n\n")
        await cmd_diff()
        print("\n\n")
        await cmd_aman()
    else:
        print(f"❌ Неизвестный режим: {mode}")
        sys.exit(1)


if __name__ == "__main__":
    asyncio.run(main())