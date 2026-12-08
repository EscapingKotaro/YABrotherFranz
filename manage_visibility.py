#!/usr/bin/env python3
"""
Скрипт управления видимостью товаров на Яндекс Маркете.

Команды:
  python3 manage_visibility.py status              — показать статистику скрытых
  python3 manage_visibility.py hide-all              — скрыть ВСЕ наши товары
  python3 manage_visibility.py unhide-all            — показать ВСЕ наши товары
  python3 manage_visibility.py hide-ours             — скрыть только наши (cndk-*)
  python3 manage_visibility.py unhide-ours           — показать только наши (cndk-*)
"""
import sys
import os

# Добавляем путь к проекту
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.config import settings
from app.services.clients.factory import get_yandex_client

# Префикс наших товаров
OUR_PREFIX = "cndk-"


def get_all_hidden(campaign_id: str) -> list[str]:
    """Получить все скрытые товары"""
    client = get_yandex_client()
    return client.get_hidden_offers(campaign_id)


def split_by_ours(offer_ids: list[str]) -> tuple[list[str], list[str]]:
    """Разделить на наши и чужие"""
    ours = [oid for oid in offer_ids if oid.startswith(OUR_PREFIX)]
    theirs = [oid for oid in offer_ids if not oid.startswith(OUR_PREFIX)]
    return ours, theirs


def cmd_status():
    """Показать статистику скрытых товаров"""
    print("📊 Статистика скрытых товаров\n")

    for account in settings.yandex_accounts:
        print(f"🏪 Кампания {account.campaign_id} ({account.crm_marketplace_name}):")

        try:
            hidden = get_all_hidden(account.campaign_id)
            ours, theirs = split_by_ours(hidden)

            print(f"   Всего скрыто: {len(hidden)}")
            print(f"   ├─ Наши (cndk-*): {len(ours)}")
            print(f"   └─ Чужие: {len(theirs)}")

            if ours:
                print(f"\n   📦 Наши скрытые товары (первые 10):")
                for oid in ours[:10]:
                    print(f"      • {oid}")
                if len(ours) > 10:
                    print(f"      ... и ещё {len(ours) - 10}")

            print()
        except Exception as e:
            print(f"   ❌ Ошибка: {e}\n")


def cmd_hide_all():
    """Скрыть все наши товары"""
    print("⚠️  Скрываем ВСЕ наши товары...\n")

    for account in settings.yandex_accounts:
        print(f"🏪 Кампания {account.campaign_id}:")

        # Получаем все наши товары из БД
        from app.database import async_session_factory
        from app.models.catalog import CatalogItem
        from sqlalchemy import select

        async def get_our_offers():
            async with async_session_factory() as session:
                result = await session.execute(
                    select(CatalogItem.external_id).where(
                        CatalogItem.channel_id == 15,  # или другой канал
                        CatalogItem.publish == True
                    )
                )
                return [row[0] for row in result.all()]

        import asyncio
        offers = asyncio.run(get_our_offers())

        if not offers:
            print("   Нет наших товаров для скрытия\n")
            continue

        print(f"   Найдено {len(offers)} наших товаров")

        try:
            client = get_yandex_client()
            result = client.hide_offers(account.campaign_id, offers)
            print(f"   ✅ Скрыто: {result.get('total_hidden', 0)}\n")
        except Exception as e:
            print(f"   ❌ Ошибка: {e}\n")


def cmd_unhide_all():
    """Показать все наши товары"""
    print("🔄 Возобновляем показ ВСЕХ наших товаров...\n")

    for account in settings.yandex_accounts:
        print(f"🏪 Кампания {account.campaign_id}:")

        try:
            hidden = get_all_hidden(account.campaign_id)
            ours, _ = split_by_ours(hidden)

            if not ours:
                print("   Нет наших скрытых товаров\n")
                continue

            print(f"   Найдено {len(ours)} наших скрытых товаров")

            client = get_yandex_client()
            result = client.unhide_offers(account.campaign_id, ours)
            print(f"   ✅ Показано: {result.get('total_unhidden', 0)}\n")
        except Exception as e:
            print(f"   ❌ Ошибка: {e}\n")


def cmd_hide_ours():
    """Скрыть только наши товары (аналог hide-all)"""
    cmd_hide_all()


def cmd_unhide_ours():
    """Показать только наши товары (аналог unhide-all)"""
    cmd_unhide_all()


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Использование:")
        print("  python3 manage_visibility.py status       # статистика скрытых")
        print("  python3 manage_visibility.py hide-all     # скрыть все наши")
        print("  python3 manage_visibility.py unhide-all   # показать все наши")
        sys.exit(1)

    cmd = sys.argv[1].lower()

    if cmd == "status":
        cmd_status()
    elif cmd == "hide-all" or cmd == "hide-ours":
        cmd_hide_all()
    elif cmd == "unhide-all" or cmd == "unhide-ours":
        cmd_unhide_all()
    else:
        print(f"❌ Неизвестная команда: {cmd}")
        sys.exit(1)
