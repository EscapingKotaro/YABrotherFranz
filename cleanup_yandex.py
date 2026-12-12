#!/usr/bin/env python3
"""
Очистка Яндекса от "мусорных" карточек, которых нет в нашей БД.

Режимы:
  python3 cleanup_yandex.py list    — показать что будет удалено (dry-run)
  python3 cleanup_yandex.py delete  — реально удалить (с подтверждением)
"""
import sys
import os
import asyncio

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import select
from app.database import async_session_factory
from app.models.catalog import Listing
from app.services.clients.factory import get_yandex_client
from app.config import settings

OUR_PREFIX = "cndk-"
DELETE_BATCH = 500


async def get_db_skus() -> set:
    """Все наши актуальные SKU из БД."""
    async with async_session_factory() as session:
        res = await session.execute(
            select(Listing.external_id)
            .where(Listing.external_id.isnot(None))
        )
        return {r[0] for r in res.all() if r[0]}


async def get_yandex_skus(business_id: str) -> set:
    """Все наши SKU из Яндекса (с пагинацией)."""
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
            print(f"  Яндекс стр. {page}: найдено {len(all_skus)} наших SKU...", flush=True)

        if not page_token:
            break

    return all_skus


async def cmd_list():
    """Только показать расхождения."""
    print("=" * 70)
    print("🔍 РЕЖИМ: СПИСОК К УДАЛЕНИЮ (без реального удаления)")
    print("=" * 70)

    business_id = settings.yandex_accounts[0].business_id

    db_skus = await get_db_skus()
    print(f"\n📦 В БД: {len(db_skus)} SKU")

    print(f"\n⏳ Загружаю каталог Яндекса...")
    ya_skus = await get_yandex_skus(business_id)
    print(f"📦 В Яндексе (cndk-*): {len(ya_skus)} SKU")

    only_in_ya = ya_skus - db_skus
    print(f"\n🗑️  Кандидатов на удаление: {len(only_in_ya)}")

    if not only_in_ya:
        print("✅ Нечего удалять — каталоги совпадают!")
        return

    # Группируем по префиксу для анализа
    by_pattern = {}
    for sku in only_in_ya:
        # Определяем "поколение" SKU
        parts = sku.split("-")
        if len(parts) >= 4 and parts[1].isdigit():
            pattern = "старый (cndk-ID-ID-...)"
        elif "eaplay" in sku.lower():
            pattern = "eaplay-тест"
        elif "biomutant" in sku.lower():
            pattern = "ручной тест"
        else:
            pattern = "другой"
        by_pattern[pattern] = by_pattern.get(pattern, 0) + 1

    print("\n📊 Распределение по типам:")
    for pattern, count in sorted(by_pattern.items(), key=lambda x: -x[1]):
        print(f"   {pattern}: {count}")

    print(f"\n📋 Первые 50 SKU к удалению:")
    for sku in sorted(only_in_ya)[:50]:
        print(f"   • {sku}")
    if len(only_in_ya) > 50:
        print(f"   ... и ещё {len(only_in_ya) - 50}")


async def cmd_delete():
    """Реальное удаление с подтверждением."""
    print("=" * 70)
    print("⚠️  РЕЖИМ: УДАЛЕНИЕ")
    print("=" * 70)

    business_id = settings.yandex_accounts[0].business_id

    db_skus = await get_db_skus()
    ya_skus = await get_yandex_skus(business_id)
    only_in_ya = ya_skus - db_skus

    print(f"\n📦 В БД: {len(db_skus)} SKU")
    print(f"📦 В Яндексе: {len(ya_skus)} SKU")
    print(f"🗑️  К удалению: {len(only_in_ya)} SKU")

    if not only_in_ya:
        print("✅ Нечего удалять!")
        return

    # Подтверждение
    print(f"\n⚠️  ВНИМАНИЕ! Будет удалено {len(only_in_ya)} карточек из Яндекса.")
    print("Это действие необратимо (карточки придется создавать заново).")
    confirm = input("\nВведите 'YES' для подтверждения: ").strip()
    if confirm != "YES":
        print("❌ Отмена.")
        return

    # Удаление пакетами
    client = get_yandex_client()
    sku_list = sorted(only_in_ya)
    total_deleted = 0
    total_errors = 0

    print(f"\n🚀 Начинаю удаление пакетами по {DELETE_BATCH}...")

    for i in range(0, len(sku_list), DELETE_BATCH):
        batch = sku_list[i:i + DELETE_BATCH]
        batch_num = i // DELETE_BATCH + 1
        total_batches = (len(sku_list) + DELETE_BATCH - 1) // DELETE_BATCH

        try:
            result = await client.delete_offer_mappings(business_id, batch)
            not_deleted = result.get("result", {}).get("notDeletedOfferIds", [])
            deleted = len(batch) - len(not_deleted)
            total_deleted += deleted
            total_errors += len(not_deleted)

            print(f"  [{batch_num}/{total_batches}] Удалено: {deleted}, "
                  f"не удалено: {len(not_deleted)} | "
                  f"Всего: {total_deleted}/{len(sku_list)}")

            if not_deleted:
                print(f"     ⚠️  Не удалены: {not_deleted[:5]}")
        except Exception as e:
            total_errors += len(batch)
            print(f"  [{batch_num}/{total_batches}] ❌ Ошибка пакета: {e}")

    print(f"\n{'='*70}")
    print(f"🏁 ИТОГО:")
    print(f"   Удалено: {total_deleted}")
    print(f"   Ошибок: {total_errors}")
    print(f"{'='*70}")


async def main():
    if len(sys.argv) < 2:
        print("Использование: python3 cleanup_yandex.py list|delete")
        sys.exit(1)

    mode = sys.argv[1].lower()

    if mode == "list":
        await cmd_list()
    elif mode == "delete":
        await cmd_delete()
    else:
        print(f"❌ Неизвестный режим: {mode}")
        sys.exit(1)


if __name__ == "__main__":
    asyncio.run(main())