#!/usr/bin/env python3
"""
Одноразовый скрипт для массовой смены категории товаров 
с "Видеоигры" на "Видеоигры в электронном формате".
"""
import asyncio
import logging
from sqlalchemy import select
from app.database import async_session_factory
from app.models.catalog import Listing
from app.services.clients.factory import get_yandex_client
from app.config import settings

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

# ID категории "Видеоигры в электронном формате" 
# (Убедись, что 70301474 или 70300218 — это правильный ID для твоего кабинета)
NEW_CATEGORY_ID = 70301474  
BATCH_SIZE = 100  # Уменьшим до 100 для большей надежности и обхода лимитов

async def main():
    client = get_yandex_client()
    business_id = settings.yandex_accounts[0].business_id

    logger.info("🔍 Подключаемся к БД и ищем товары с префиксом 'cndk-'...")
    
    async with async_session_factory() as session:
        result = await session.execute(
            select(Listing.external_id).where(
                Listing.external_id.like('cndk-%'),
                Listing.status == 'published'
            )
        )
        skus = [row[0] for row in result.all()]

    if not skus:
        logger.warning("⚠️ Товары не найдены. Проверь префикс или статус в БД.")
        return

    logger.info(f"📦 Найдено {len(skus)} товаров для обновления категории.")
    logger.info(f"🎯 Новая категория ID: {NEW_CATEGORY_ID}")
    
    confirm = input("Продолжить? (yes/no): ").strip().lower()
    if confirm != 'yes':
        logger.info("❌ Отменено пользователем.")
        return

    total_batches = (len(skus) + BATCH_SIZE - 1) // BATCH_SIZE
    
    for i in range(0, len(skus), BATCH_SIZE):
        batch = skus[i:i+BATCH_SIZE]
        batch_num = (i // BATCH_SIZE) + 1
        
        logger.info(f"🚀 Обработка пачки {batch_num}/{total_batches} ({len(batch)} товаров)...")

        # Формируем payload ТОЛЬКО с ID и новой категорией
        offer_mappings = [
            {
                "offer": {
                    "offerId": sku,
                    "marketCategoryId": NEW_CATEGORY_ID
                }
            }
            for sku in batch
        ]

        try:
            # 🔥 ИСПОЛЬЗУЕМ ПРАВИЛЬНЫЙ МЕТОД, который сам добавляет Api-Key и заголовки!
            result = await client.update_offer_mappings(business_id, offer_mappings)
            
            if result.get("status") == "OK":
                logger.info(f"✅ Пачка {batch_num} успешно обновлена.")
            else:
                logger.error(f"❌ Ошибка API для пачки {batch_num}: {result}")
                
        except Exception as e:
            logger.error(f"❌ Критическая ошибка при обновлении пачки {batch_num}: {e}")
        
        # Небольшая задержка, чтобы не упереться в лимиты Яндекса (RPS)
        await asyncio.sleep(1.0)

    logger.info("🎉 Обновление категории для всех товаров завершено!")

if __name__ == "__main__":
    asyncio.run(main())