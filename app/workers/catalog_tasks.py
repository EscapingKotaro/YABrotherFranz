# app/workers/catalog_tasks.py
import logging
from arq import ArqRedis
import os  

from app.database import async_session_factory
from app.services.catalog_sync import CatalogSyncService

logger = logging.getLogger(__name__)


async def sync_catalog_task(ctx: dict):
    """
    ARQ задача: синхронизация каталога для всех каналов.
    Запускается периодически (каждые 15 минут) или по событию.
    """
    logger.info("[CatalogWorker] Starting catalog sync task")
    
    async with async_session_factory() as session:
        sync_service = CatalogSyncService()
        
        # Инициализировать модуль (если ещё не инициализирован)
        init_result = await sync_service.initialize_module(session)
        
        if not init_result.get("success"):
            logger.error(f"[CatalogWorker] Initialization failed: {init_result}")
            return
        
        channels = init_result.get("channels", [])
        
        # Синхронизировать каждый канал
        for channel_id in channels:
            try:
                result = await sync_service.sync_channel(session, channel_id)
                logger.info(f"[CatalogWorker] Channel {channel_id}: {result}")
                
                # Обработать запросы на снятие
                removal_result = await sync_service.process_removal_requests(session, channel_id)
                logger.info(f"[CatalogWorker] Removal requests for {channel_id}: {removal_result}")
                
            except Exception as e:
                logger.error(f"[CatalogWorker] Error syncing channel {channel_id}: {e}")
                # Продолжаем с другими каналами
    
    logger.info("[CatalogWorker] ✅ Catalog sync task completed")


async def process_removal_requests_task(ctx: dict, channel_id: int):
    """ARQ задача: обработать запросы на снятие для конкретного канала"""
    logger.info(f"[CatalogWorker] Processing removal requests for channel {channel_id}")
    
    async with async_session_factory() as session:
        sync_service = CatalogSyncService()
        result = await sync_service.process_removal_requests(session, channel_id)
        logger.info(f"[CatalogWorker] ✅ Removal requests processed: {result}")


# 🔥 НОВАЯ ЗАДАЧА: Восстановление остатков до 100
async def restore_stocks_task(ctx: dict):
    """
    ARQ задача: периодическое восстановление остатков до 100 для активных товаров.
    Запускается раз в 20 минут.
    """
    logger.info("[CatalogWorker] 🔄 Starting stocks restoration task")

    async with async_session_factory() as session:
        sync_service = CatalogSyncService()

        try:
            result = await sync_service.restore_stocks_to_100(session)
            logger.info(f"[CatalogWorker] ✅ Stocks restoration completed: {result}")
        except Exception as e:
            logger.error(f"[CatalogWorker] ❌ Error restoring stocks: {e}")

    logger.info("[CatalogWorker] 🔄 Stocks restoration task finished")


async def sync_catalog_delta_task(ctx: dict):
    from app.services.delta_sync import run_delta
    ids = [int(x) for x in os.getenv("SYNC_CHANNEL_IDS", "").split(",") if x.strip()]
    if not ids:
        logger.warning("[DeltaWorker] SYNC_CHANNEL_IDS не задан")
        return
    hide_mode = os.getenv("DELTA_HIDE_MODE", "off")          # off|lost|orphans|all
    revive = os.getenv("DELTA_REVIVE", "0").lower() in ("1", "true", "yes")
    force = os.getenv("DELTA_FORCE_HIDE", "0").lower() in ("1", "true", "yes")
    for ch in ids:
        try:
            res = await run_delta(ch, apply=True, hide_mode=hide_mode, revive=revive, force=force)
            logger.info(f"[DeltaWorker] channel {ch}: {res}")
        except Exception as e:
            logger.error(f"[DeltaWorker] ❌ channel {ch}: {e}")