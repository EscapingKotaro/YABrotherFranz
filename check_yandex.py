#!/usr/bin/env python3
"""
Проверка соответствия локальной БД и каталога Яндекс Маркета.

Режимы:
  python3 check_yandex.py status   — общая статистика + дубли SKU
  python3 check_yandex.py diff     — расхождения между БД и Яндексом
  python3 check_yandex.py full     — status + diff вместе
"""
import sys
import os
import asyncio

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import select, func
from app.database import async_session_factory
from app.models.catalog import Listing, CatalogItem
from app.services.clients.factory import get_yandex_client
from app.config import settings

OUR_PREFIX = "cndk-"


async def get_db_listings():
    """Получить все published listings из БД."""
    async with async_session_factory() as session:
        res = await session.execute(
            select(Listing.external_id, Listing.status, Listing.channel_id)
            .where(Listing.external_id.isnot(None))
        )
        return res.all()


async def get_db_dupes():
    """Найти дубли external_id в БД."""
    async with async_session_factory() as session:
        res = await session.execute(
            select(Listing.external_id, func.count(Listing.id).label('cnt'))
            .where(Listing.external_id.isnot(None))
            .group_by(Listing.external_id)
            .having(func.count(Listing.id) > 1)
        )
        return res.all()


async def get_yandex_skus(business_id: str) -> set:
    """Получить все наши SKU из Яндекса (с пагинацией)."""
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


async def cmd_status():
    print("=" * 70)
    print("📊 СТАТИСТИКА ЛОКАЛЬНОЙ БД")
    print("=" * 70)

    async with async_session_factory() as session:
        # Всего listings
        total = (await session.execute(select(func.count(Listing.id)))).scalar() or 0
        # По статусам
        by_status = (await session.execute(
            select(Listing.status, func.count(Listing.id))
            .group_by(Listing.status)
        )).all()
        # С group_id
        with_group = (await session.execute(
            select(func.count(Listing.id)).where(Listing.group_id.isnot(None))
        )).scalar() or 0
        # Без group_id
        without_group = (await session.execute(
            select(func.count(Listing.id)).where(Listing.group_id.is_(None))
        )).scalar() or 0
        # CatalogItem
        items_total = (await session.execute(select(func.count(CatalogItem.id)))).scalar() or 0
        items_published = (await session.execute(
            select(func.count(CatalogItem.id)).where(CatalogItem.publish == True)
        )).scalar() or 0

    print(f"  Listings всего:          {total}")
    for status, cnt in sorted(by_status, key=lambda x: -x[1]):
        print(f"    ├─ {status or 'NULL':<12s} {cnt}")
    print(f"  С группой (group_id):    {with_group}")
    print(f"  Без группы:              {without_group}")
    print(f"  CatalogItem всего:       {items_total}")
    print(f"  CatalogItem published:   {items_published}")

    # Дубли SKU
    dupes = await get_db_dupes()
    print(f"\n🔍 ДУБЛИ SKU В БД: {len(dupes)}")
    if dupes:
        for sku, cnt in sorted(dupes, key=lambda x: -x[1])[:20]:
            print(f"   ❌ {sku} — встречается {cnt} раз")
        if len(dupes) > 20:
            print(f"   ... и ещё {len(dupes) - 20}")
    else:
        print("   ✅ Дублей нет")


async def cmd_diff():
    print("=" * 70)
    print("🔍 РАСХОЖДЕНИЯ МЕЖДУ БД И ЯНДЕКСОМ")
    print("=" * 70)

    business_id = settings.yandex_accounts[0].business_id

    # 1. SKU из БД (published)
    rows = await get_db_listings()
    db_skus = {r[0] for r in rows if r[0] and r[0].startswith(OUR_PREFIX) and r[1] == 'published'}
    print(f"\n📦 В БД (published, cndk-*): {len(db_skus)}")

    # 2. SKU из Яндекса
    print(f"\n⏳ Загружаю каталог Яндекса (business_id={business_id})...")
    ya_skus = await get_yandex_skus(business_id)
    print(f"📦 В Яндексе (cndk-*): {len(ya_skus)}")

    # 3. Сравнение
    only_in_db = db_skus - ya_skus
    only_in_ya = ya_skus - db_skus
    in_both = db_skus & ya_skus

    print(f"\n{'='*70}")
    print(f"📊 СРАВНЕНИЕ")
    print(f"{'='*70}")
    print(f"  ✅ В обоих местах:      {len(in_both)}")
    print(f"  ⚠️  Только в БД:        {len(only_in_db)}  (не дошли до Яндекса)")
    print(f"  ⚠️  Только в Яндексе:   {len(only_in_ya)}  (нет в нашей БД)")

    if only_in_db:
        print(f"\n🔴 Только в БД (первые 20):")
        for sku in sorted(only_in_db)[:20]:
            print(f"   • {sku}")
        if len(only_in_db) > 20:
            print(f"   ... и ещё {len(only_in_db) - 20}")

    if only_in_ya:
        print(f"\n🟡 Только в Яндексе (первые 20):")
        for sku in sorted(only_in_ya)[:20]:
            print(f"   • {sku}")
        if len(only_in_ya) > 20:
            print(f"   ... и ещё {len(only_in_ya) - 20}")


async def main():
    if len(sys.argv) < 2:
        print("Использование: python3 check_yandex.py status|diff|full")
        sys.exit(1)

    mode = sys.argv[1].lower()

    if mode == "status":
        await cmd_status()
    elif mode == "diff":
        await cmd_diff()
    elif mode == "full":
        await cmd_status()
        print("\n\n")
        await cmd_diff()
    else:
        print(f"❌ Неизвестный режим: {mode}")
        sys.exit(1)


if __name__ == "__main__":
    asyncio.run(main())