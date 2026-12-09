#!/usr/bin/env python3
"""
Управление видимостью НАШИХ товаров на Яндекс Маркете.
  status      — сколько скрыто (наши / чужие отдельной строкой)
  hide-all    — скрыть все наши товары (SKU из БД listings)
  unhide-all  — вернуть все наши скрытые товары

Запуск (внутри контейнера, т.к. там зависимости):
  docker-compose exec api python /code/manage_visibility.py status
"""
import sys
import os
import asyncio

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from app.config import settings
from app.services.clients.factory import get_yandex_client

OUR_PREFIX = "cndk-"


async def get_our_skus_from_db() -> list:
    """Наши артикулы = все published listings в БД."""
    from app.database import async_session_factory
    from app.models.catalog import Listing
    from sqlalchemy import select
    async with async_session_factory() as session:
        res = await session.execute(
            select(Listing.external_id).where(Listing.status == "published")
        )
        return [r[0] for r in res.all()]


async def cmd_status():
    client = get_yandex_client()
    for acc in settings.yandex_accounts:
        hidden = await client.get_hidden_offers(acc.campaign_id)
        ours = [h for h in hidden if h.startswith(OUR_PREFIX)]
        theirs = [h for h in hidden if not h.startswith(OUR_PREFIX)]
        print(f"🏪 Кампания {acc.campaign_id} ({acc.crm_marketplace_name}):")
        print(f"   Всего скрыто:        {len(hidden)}")
        print(f"   ├─ Наши (cndk-*):    {len(ours)}")
        print(f"   └─ Чужие (не трогаем): {len(theirs)}")
        if theirs:
            print(f"      пример чужих: {theirs[:5]}")
        print()


async def cmd_hide_all(campaign_id: str = None):
    client = get_yandex_client()
    our_skus = await get_our_skus_from_db()
    print(f"📦 Наши SKU в БД (published): {len(our_skus)}")

    accounts = settings.yandex_accounts
    if campaign_id:
        accounts = [a for a in accounts if a.campaign_id == campaign_id]
        if not accounts:
            print(f"❌ Кампания {campaign_id} не найдена в конфиге")
            return

    for acc in accounts:
        already = set(await client.get_hidden_offers(acc.campaign_id))
        to_hide = [s for s in our_skus if s not in already]
        if not to_hide:
            print(f"🏪 Кампания {acc.campaign_id}: всё уже скрыто (0 к отправке)")
            continue
        await client.hide_offers(acc.campaign_id, to_hide)
        print(f"🏪 Кампания {acc.campaign_id}: ✅ отправлено на скрытие {len(to_hide)} SKU")


async def cmd_unhide_all(campaign_id: str = None):
    client = get_yandex_client()
    accounts = settings.yandex_accounts
    if campaign_id:
        accounts = [a for a in accounts if a.campaign_id == campaign_id]

    for acc in accounts:
        hidden = await client.get_hidden_offers(acc.campaign_id)
        ours = [h for h in hidden if h.startswith(OUR_PREFIX)]  # 🔥 чужие не трогаем
        if not ours:
            print(f"🏪 Кампания {acc.campaign_id}: наших скрытых нет")
            continue
        await client.unhide_offers(acc.campaign_id, ours)
        print(f"🏪 Кампания {acc.campaign_id}: ✅ возвращено на витрину {len(ours)} SKU")


def main():
    if len(sys.argv) < 2:
        print("usage: manage_visibility.py status|hide-all|unhide-all [campaign_id]")
        sys.exit(1)

    cmd = sys.argv[1].lower()
    cid = sys.argv[2] if len(sys.argv) > 2 else None

    if cmd == "status":
        asyncio.run(cmd_status())
    elif cmd in ("hide-all", "hide-ours"):
        asyncio.run(cmd_hide_all(cid))
    elif cmd in ("unhide-all", "unhide-ours"):
        asyncio.run(cmd_unhide_all(cid))
    else:
        print(f"❌ Неизвестная команда: {cmd}")
        sys.exit(1)


if __name__ == "__main__":
    main()
