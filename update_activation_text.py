#!/usr/bin/env python3
"""
Скрипт для массового обновления текста инструкции по активации (parameterId: 16382542)
для всех товаров, начинающихся на 'cndk-'.
"""
import asyncio
import logging
from app.services.clients.factory import get_yandex_client
from app.config import settings

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

NEW_ACTIVATION_TEXT = (
    "После оплаты вам придет электронный код подтверждения на указанный email и ссылка на страницу для активации. "
    "После активации кода вы сможете установить игру на вашей консоли. "
    "Для отдельных позиций может быть необходима ручная обработка - осуществляем техподдержку ежедневно, с 9:00 до 23:00 МСК."
)

CATEGORY_FALLBACK = 70301474   # "Видеоигры в электронном формате"
PARAMETER_ID = 16382542        # Инструкция по активации
BATCH_SIZE = 100

async def collect_offers(client, business_id: str) -> dict:
    """Возвращает {offerId: marketCategoryId} по всем нашим товарам."""
    offers = {}
    empty_category = []
    page_token = None

    while True:
        resp = await client.get_offer_mappings(
            business_id=business_id, limit=200, page_token=page_token
        )
        result = resp.get("result", {})
        for m in result.get("offerMappings", []):
            offer = m.get("offer", {})
            oid = offer.get("offerId", "")
            if not oid.startswith("cndk-"):
                continue
            cat = offer.get("marketCategoryId")
            if not cat:
                empty_category.append(oid)
            offers[oid] = cat or CATEGORY_FALLBACK

        page_token = result.get("paging", {}).get("nextPageToken")
        if not page_token:
            break

    if empty_category:
        logger.warning(f"⚠️ У {len(empty_category)} товаров категория ПУСТАЯ — восстановим в {CATEGORY_FALLBACK}")
        for oid in empty_category[:10]:
            logger.warning(f"   • {oid}")

    return offers

async def main():
    client = get_yandex_client()
    business_id = settings.yandex_accounts[0].business_id

    logger.info("🔍 Начинаем поиск товаров cndk-* в Яндекс Маркете...")

    all_cndk_offers = []
    page_token = None

    # 1. Собираем все наши offerId
    while True:
        resp = await client.get_offer_mappings(business_id=business_id, limit=200, page_token=page_token)
        mappings = resp.get("result", {}).get("offerMappings", [])

        for m in mappings:
            oid = m.get("offer", {}).get("offerId", "")
            if oid.startswith("cndk-"):
                all_cndk_offers.append(oid)

        page_token = resp.get("result", {}).get("paging", {}).get("nextPageToken")
        if not page_token:
            break

    logger.info(f"✅ Найдено {len(all_cndk_offers)} товаров для обновления.")

    if not all_cndk_offers:
        return

    confirm = input("Продолжить и обновить текст активации? (yes/no): ").strip().lower()
    if confirm != 'yes':
        logger.info("❌ Отменено.")
        return

    # 2. Обновляем батчами
    total_updated = 0
    for i in range(0, len(all_cndk_offers), BATCH_SIZE):
        batch = all_cndk_offers[i:i+BATCH_SIZE]
        batch_num = (i // BATCH_SIZE) + 1
        total_batches = (len(all_cndk_offers) + BATCH_SIZE - 1) // BATCH_SIZE

        logger.info(f"🚀 Обработка пачки {batch_num}/{total_batches} ({len(batch)} товаров)...")

        offer_mappings = [
            {
                "offer": {
                    "offerId": oid,
                    "marketCategoryId": offers[oid],   # 🔥 ОБЯЗАТЕЛЬНО вместе с parameterValues
                    "parameterValues": [
                        {"parameterId": PARAMETER_ID, "value": NEW_ACTIVATION_TEXT}
                    ],
                }
            }
            for oid in batch
        ]

        try:
            result = await client.update_offer_mappings(business_id, offer_mappings)
            if result.get("status") == "OK":
                total_updated += len(batch)
                logger.info(f"   ✅ Пачка {batch_num} успешно обновлена.")
            else:
                logger.error(f"   ❌ Ошибка API для пачки {batch_num}: {result}")
        except Exception as e:
            logger.error(f"   ❌ Исключение при обновлении пачки {batch_num}: {e}")

        # Небольшая пауза, чтобы не превысить лимиты Яндекса
        await asyncio.sleep(1.5)

    logger.info(f"🎉 Готово! Обновлено {total_updated} из {len(all_cndk_offers)} товаров.")

if __name__ == "__main__":
    asyncio.run(main())
