#!/usr/bin/env python3
"""Сравнивает цены Аман vs наша БД. Только чтение."""
import asyncio, os, sys
from sqlalchemy import select
from app.database import async_session_factory
from app.models.catalog import Listing
from app.services.clients.factory import get_cndk_client
from app.services.catalog_sync import CatalogSyncService, BAD_INTENTS

LIMIT_PAGES = int(os.getenv("CHECK_PAGES", "3"))   # 3 страницы ≈ 300 слотов
CHANNEL_ID = int(os.getenv("CHECK_CHANNEL", "15"))

async def main():
    cndk = get_cndk_client()
    svc = CatalogSyncService()

    async with async_session_factory() as s:
        rows = (await s.execute(select(Listing.external_id, Listing.reported_price_amount))).all()
    db = {r[0]: r[1] for r in rows}

    cursor, page, stale, missing, same = None, 0, [], [], 0
    while page < LIMIT_PAGES:
        page += 1
        resp = await cndk.get_slots(channel_id=CHANNEL_ID, cursor=cursor, wait=0,
                                    presentation=True, publishing_or_covered=True)
        for slot in resp.get("slots", []):
            if not slot.get("publish") or slot.get("intent_reason") in BAD_INTENTS:
                continue
            t = slot.get("target") or {}
            if not t:
                continue
            sku = svc._gen_external_id(slot)
            aman_price = t.get("amount")
            if sku not in db:
                missing.append((sku, aman_price))
            elif str(db[sku]) != str(aman_price):
                stale.append((sku, db[sku], aman_price))
            else:
                same += 1
        cursor = resp.get("next_cursor")
        if not cursor:
            break

    print(f"\n📊 Проверено страниц: {page}")
    print(f"   ✅ цена совпадает:      {same}")
    print(f"   🔴 цена УСТАРЕЛА:       {len(stale)}")
    print(f"   ⚪ нет в БД (новые):    {len(missing)}")
    for sku, was, now in stale[:20]:
        print(f"   • {sku}: БД={was} → Аман={now}")
    for sku, p in missing[:10]:
        print(f"   + {sku} ({p})")

if __name__ == "__main__":
    asyncio.run(main())