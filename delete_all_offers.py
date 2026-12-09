#!/usr/bin/env python3
"""
Массовое удаление всех наших карточек из Яндекс Маркета.
Берёт external_id из локальной БД (listings) и отправляет в Яндекс пакетами по 500.
"""
import sys
import os
import asyncio

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from app.database import async_session_factory
from app.models.catalog import Listing
from app.services.clients.factory import get_yandex_client
from app.config import settings
from sqlalchemy import select

BATCH_SIZE = 500
OUR_PREFIX = "cndk-"


async def main():
    client = get_yandex_client()
    business_id = settings.yandex_accounts[0].business_id

    async with async_session_factory() as session:
        res = await session.execute(select(Listing.external_id))
        all_ids = [r[0] for r in res.all() if r[0] and r[0].startswith(OUR_PREFIX)]

    print(f"📦 Найдено в БД: {len(all_ids)} наших карточек")
    if not all_ids:
        print("❌ Нечего удалять")
        return

    print(f"🚀 Отправляем в Яндекс пакетами по {BATCH_SIZE}...")
    total_deleted = 0
    total_not_deleted = 0

    for i in range(0, len(all_ids), BATCH_SIZE):
        batch = all_ids[i:i+BATCH_SIZE]
        try:
            result = await client.delete_offer_mappings(business_id, batch)
            not_del = result.get("result", {}).get("notDeletedOfferIds", [])
            total_deleted += len(batch) - len(not_del)
            total_not_deleted += len(not_del)
            print(f"  ✅ Пакет {i//BATCH_SIZE + 1}: удалено {len(batch) - len(not_del)}, не удалено {len(not_del)}")
        except Exception as e:
            print(f"  ❌ Пакет {i//BATCH_SIZE + 1} ошибка: {e}")

    print(f"\n{'='*60}")
    print(f"🏁 ИТОГО:")
    print(f"   Удалено: {total_deleted}")
    print(f"   Не удалено: {total_not_deleted}")
    print(f"{'='*60}")


if __name__ == "__main__":
    asyncio.run(main())
