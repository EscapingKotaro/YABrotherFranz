#services/chat_bridge.py
import logging
from sqlalchemy import select

from app.database import async_session_factory
from app.models.order import Order
from app.services.clients.factory import get_yandex_client, get_crm_client
from app.config import settings

logger = logging.getLogger(__name__)

# Кэшируем только базовый контекст чата (customer_name, order_id) —
# эти данные не меняются после создания чата
_CHAT_CACHE: dict = {}


def _account_by_business(business_id: str):
    return next((a for a in settings.yandex_accounts if str(a.business_id) == str(business_id)), None)


async def _load_order_data(order_id) -> dict:
    """
    Тянем из БД товар, артикул, цену и код.
    Вызываем КАЖДЫЙ РАЗ — код появляется после доставки, не раньше.
    """
    if not order_id:
        return {}

    async with async_session_factory() as session:
        res = await session.execute(
            select(Order).where(Order.order_id == str(order_id))
        )
        order = res.scalar_one_or_none()

    if not order:
        # Заказ ещё не упал в БД (race condition: CHAT_CREATED пришёл раньше webhook)
        # Вернёмся к нему на следующем MESSAGE_SENT
        return {}

    names, articles = [], []
    for it in (order.items_data or []):
        if not isinstance(it, dict):
            continue
        # Точные ключи из fulfillment.py
        name = it.get("offerName") or it.get("name")
        if name:
            names.append(str(name))
        art = it.get("offerId") or it.get("sku")
        if art:
            articles.append(str(art))

    return {
        "product_name":    ", ".join(names) if names else None,
        "product_article": ", ".join(articles) if articles else None,
        "product_price":   order.total_amount,   # общая цена заказа
        "code":            order.code_value,     # наш код (пустой до доставки)
    }


class ChatBridgeService:
    def __init__(self):
        self.yandex = get_yandex_client()
        self.crm = get_crm_client()

    async def _ensure_crm_chat(self, business_id: str, chat_id: int):
        acc = _account_by_business(business_id) or settings.yandex_accounts[0]
        marketplace = acc.crm_marketplace_name

        # 1. Контекст чата (кэшируем — он не меняется)
        ctx = _CHAT_CACHE.get(chat_id)
        if not ctx:
            info = await self.yandex.get_chat_by_id(business_id, chat_id)
            r = info.get("result", {})
            context = r.get("context") or {}
            customer = (context.get("customer") or {}).get("name") or "Покупатель"
            order_id = context.get("orderId") or r.get("orderId")
            ctx = {"customer_name": customer, "order_id": order_id}
            _CHAT_CACHE[chat_id] = ctx

        # 2. Данные заказа (тянем КАЖДЫЙ РАЗ — код может появиться после доставки)
        od = await _load_order_data(ctx.get("order_id"))

        # 3. Формируем payload для CRM
        payload = {
            "marketplace": marketplace,
            "chat_id": str(chat_id),
            "external_chat_id": str(chat_id),
            "customer_name": ctx["customer_name"],
        }

        # Товар: реальное название из заказа, иначе заглушка
        if od.get("product_name"):
            payload["product_name"] = od["product_name"]
        elif ctx.get("order_id"):
            payload["product_name"] = f"Заказ #{ctx['order_id']}"

        # 🔥 Новые поля: артикул, цена, код
        if od.get("product_article"):
            payload["product_article"] = od["product_article"]
        if od.get("product_price") is not None:
            payload["product_price"] = od["product_price"]
        if od.get("code"):
            payload["code"] = od["code"]

        res = await self.crm.create_chat(payload)  # идемпотентно: create или update
        return res, marketplace

    # handle_chat_created, handle_message_sent, process_outgoing_messages — БЕЗ ИЗМЕНЕНИЙ
    # они уже вызывают _ensure_crm_chat, значит новый payload подхватится автоматически

    async def handle_chat_created(self, business_id: str, chat_id: int) -> dict:
        res, mp = await self._ensure_crm_chat(business_id, chat_id)
        logger.info(f"[ChatBridge] ✅ CHAT_CREATED chat={chat_id} -> CRM {res.get('chat_id')}")
        return {"success": True, "crm_chat_id": res.get("chat_id")}

    async def handle_message_sent(self, business_id: str, chat_id: int, message_id) -> dict:
        _, mp = await self._ensure_crm_chat(business_id, chat_id)
        try: mid = int(message_id)
        except (TypeError, ValueError): mid = 0

        if mid > 0:
            raw = await self.yandex.get_message(business_id, chat_id, mid)
            logger.info(f"[ChatBridge] 🔍 raw result: {raw.get('result')}")
            msgs = [raw.get("result", {})]
        else:
            hist = await self.yandex.get_chat_history(business_id, chat_id, limit=20)
            msgs = hist.get("result", {}).get("messages", [])

        batch = []
        for m in msgs:
            sender = (m.get("sender") or "").upper()
            text = m.get("message", "")
            ext = str(m.get("messageId") or message_id or "")
            logger.info(f"[ChatBridge] 🔍 sender={sender!r} text={text!r}")

            if sender == "PARTNER":
                # менеджер: add_message (CRM дедупит по тексту)
                r = await self.crm.add_message({
                    "marketplace": mp, "external_chat_id": str(chat_id),
                    "sender": "manager", "text": text,
                    "sent_at": m.get("createdAt"), "external_message_id": ext,
                })
                logger.info(f"[ChatBridge] 🔍 manager add_message resp: {r}")
            else:
                batch.append({
                    "marketplace": mp, "external_chat_id": str(chat_id),
                    "sender": "customer" if sender == "CUSTOMER" else "system",
                    "text": text, "sent_at": m.get("createdAt"), "external_message_id": ext,
                })

        if batch:
            r = await self.crm.add_messages_batch(batch)
            logger.info(f"[ChatBridge] 🔍 batch resp: {r}")
        return {"success": True}

    async def process_outgoing_messages(self, session, crm_marketplace_name: str, business_id: str) -> dict:
        tasks = (await self.crm.get_pending_tasks(crm_marketplace_name, 50)).get("tasks", [])
        logger.info(f"[ChatBridge] 📤 {crm_marketplace_name}: {len(tasks)} pending")
        processed = errors = 0
        for t in tasks:
            chat, msg = t.get("chat", {}), t.get("message", {})
            ext = chat.get("external_chat_id")
            text = msg.get("text") or ""
            try:
                if not ext: raise ValueError("no external_chat_id")
                if not text: raise ValueError("empty text (media пока не поддержан)")
                await self.yandex.send_chat_message(business_id, ext, text)
                await self.crm.update_task_status({"task_id": t["task_id"], "status": "sent"})
                processed += 1
            except Exception as e:
                errors += 1
                logger.error(f"[ChatBridge] ❌ outgoing task {t.get('task_id')}: {e}")
                try:
                    await self.crm.update_task_status({"task_id": t["task_id"], "status": "failed", "error_message": str(e)})
                except Exception: pass
        return {"processed": processed, "errors": errors}
