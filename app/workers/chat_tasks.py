# app/workers/chat_tasks.py
import logging
from arq import ArqRedis

from app.database import async_session_factory
from app.services.chat_bridge import ChatBridgeService
from app.config import settings

logger = logging.getLogger(__name__)


async def poll_crm_tasks(ctx: dict):
    logger.info("[ChatWorker] ⏰ poll tick")
    async with async_session_factory() as session:
        bridge = ChatBridgeService()
        for account in settings.yandex_accounts:
            try:
                result = await bridge.process_outgoing_messages(
                    session=session,
                    crm_marketplace_name=account.crm_marketplace_name,
                    business_id=account.business_id,
                )
                logger.info(f"[ChatWorker] {account.crm_marketplace_name}: {result}")
            except Exception as e:
                logger.error(f"[ChatWorker] Error {account.crm_marketplace_name}: {e}")

async def process_chat_event(ctx: dict, notification: dict):
    from app.services.chat_bridge import ChatBridgeService
    bridge = ChatBridgeService()
    nt = notification.get("notificationType")
    bid = str(notification.get("businessId"))
    cid = int(notification.get("chatId"))
    if nt == "CHAT_CREATED":
        await bridge.handle_chat_created(bid, cid)
    elif nt == "CHAT_MESSAGE_SENT":
        await bridge.handle_message_sent(bid, cid, notification.get("messageId"))
