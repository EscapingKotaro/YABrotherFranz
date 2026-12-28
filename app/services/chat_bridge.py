# services/chat_bridge.py
import logging
from sqlalchemy import select

from app.database import async_session_factory
from app.models.order import Order
from app.services.clients.factory import get_yandex_client, get_crm_client
from app.config import settings

logger = logging.getLogger(__name__)

import mimetypes
import httpx

import asyncio
import mimetypes
import httpx

YANDEX_FILE_MAX = 5 * 1024 * 1024   # 5 МБ по доке Яндекса


def _crm_media_url(name: str) -> str:
    """image.name из CRM — относительный путь (messages/images/x.png)."""
    if not name:
        return ""
    if name.startswith(("http://", "https://")):
        return name
    base = (settings.crm_media_url or f"{settings.crm_api_url.rstrip('/')}/media/").rstrip("/")
    return f"{base}/{name.lstrip('/')}"


async def _download_crm_media(name: str):
    """Скачиваем файл из CRM. Возвращает (bytes, filename) или None."""
    url = _crm_media_url(name)
    if not url:
        return None
    filename = name.rsplit("/", 1)[-1] or "file"
    try:
        async with httpx.AsyncClient(timeout=60.0, follow_redirects=True) as c:
            r = await c.get(url)
            if r.status_code in (401, 403):
                r = await c.get(url, headers={"X-API-Key": settings.crm_api_key})
            if r.status_code != 200:
                logger.error(f"[ChatBridge] ❌ CRM media {r.status_code}: {url}")
                return None
            logger.info(f"[ChatBridge] 📥 скачано {len(r.content)} байт: {url}")
            return r.content, filename
    except Exception as e:
        logger.error(f"[ChatBridge] ❌ CRM media download failed: {e}")
        return None


def _is_temporary_error(e: Exception) -> bool:
    """429/5xx/сеть — временные: задачу НЕ помечаем failed, пусть повторится."""
    if isinstance(e, httpx.HTTPStatusError):
        return e.response.status_code == 429 or e.response.status_code >= 500
    return isinstance(e, (httpx.TimeoutException, httpx.TransportError))

MEDIA_MAX_BYTES = 20 * 1024 * 1024
CRM_TEXT_MAX = 4500
CRM_BATCH_MAX = 500

_MAGIC = [
    (b"\xff\xd8\xff",        "image", "image/jpeg", ".jpg"),
    (b"\x89PNG\r\n\x1a\n",   "image", "image/png",  ".png"),
    (b"GIF87a",              "image", "image/gif",  ".gif"),
    (b"GIF89a",              "image", "image/gif",  ".gif"),
    (b"\x1a\x45\xdf\xa3",    "video", "video/webm",  ".webm"),
]
_IMG_EXT = (".jpg", ".jpeg", ".png", ".gif", ".webp")
_VID_EXT = (".mp4", ".mov", ".avi", ".mkv", ".webm")


def _extract_attachments(msg: dict) -> list[dict]:
    out = []
    for p in (msg.get("payload") or []):
        if isinstance(p, dict) and p.get("url"):
            out.append({"name": p.get("name") or "file", "url": p["url"]})
    return out


def _fix_name(name: str, ext: str, kind: str) -> str:
    allowed = _IMG_EXT if kind == "image" else _VID_EXT
    return name if name.lower().endswith(allowed) else (name or "file") + ext


def _sniff_media(name: str, content: bytes, http_ct: str):
    """(kind, mime, filename) по содержимому — Яндекс любит octet-stream."""
    for sig, kind, mime, ext in _MAGIC:
        if content.startswith(sig):
            return kind, mime, _fix_name(name, ext, kind)
    if content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        return "image", "image/webp", _fix_name(name, ".webp", "image")
    if content[4:8] == b"ftyp":
        return "video", "video/mp4", _fix_name(name, ".mp4", "video")

    ct = (http_ct or "").split(";")[0].strip().lower()
    if ct.startswith("image/"):
        return "image", ct, _fix_name(name, mimetypes.guess_extension(ct) or ".jpg", "image")
    if ct.startswith("video/"):
        return "video", ct, _fix_name(name, ".mp4", "video")
    return None, None, name


async def _download_media(url: str, business_id: str):
    """Тянем файл. Если ссылка закрытая — повторяем с Api-Key."""
    acc = _account_by_business(business_id) or settings.yandex_accounts[0]
    try:
        async with httpx.AsyncClient(timeout=60.0, follow_redirects=True) as c:
            r = await c.get(url)
            if r.status_code in (401, 403):
                logger.info("[ChatBridge] 🔑 ссылка закрытая, повторяю с Api-Key")
                r = await c.get(url, headers={"Api-Key": acc.api_key})
            if r.status_code != 200:
                logger.error(f"[ChatBridge] ❌ download {r.status_code}: {url[:120]}")
                return None
            if len(r.content) > MEDIA_MAX_BYTES:
                logger.error(f"[ChatBridge] ❌ файл {len(r.content)} байт > лимита")
                return None
            return r.content, r.headers.get("Content-Type", "")
    except Exception as e:
        logger.error(f"[ChatBridge] ❌ download failed: {e}")
        return None

# Кэшируем только базовый контекст чата (customer_name, order_id)
_CHAT_CACHE: dict = {}


def _account_by_business(business_id: str):
    return next((a for a in settings.yandex_accounts if str(a.business_id) == str(business_id)), None)


async def _load_order_data(order_id) -> dict:
    """
    Тянем из БД товар, артикул, цену и код.
    Вызываем КАЖДЫЙ РAZ — код появляется после доставки, не раньше.
    """
    if not order_id:
        return {}

    async with async_session_factory() as session:
        res = await session.execute(
            select(Order).where(Order.order_id == str(order_id))
        )
        order = res.scalar_one_or_none()

    if not order:
        return {}

    names, articles = [], []
    for it in (order.items_data or []):
        if not isinstance(it, dict):
            continue
        name = it.get("offerName") or it.get("name")
        if name:
            names.append(str(name))
        art = it.get("offerId") or it.get("sku")
        if art:
            articles.append(str(art))

    return {
        "product_name":    ", ".join(names) if names else None,
        "product_article": ", ".join(articles) if articles else None,
        "product_price":   order.total_amount,
        "code":            order.code_value,
    }


class ChatBridgeService:
    def __init__(self):
        self.yandex = get_yandex_client()
        self.crm = get_crm_client()

    async def _ensure_crm_chat(self, business_id: str, chat_id: int):
        acc = _account_by_business(business_id) or settings.yandex_accounts[0]
        marketplace = acc.crm_marketplace_name

        # 1. Контекст чата (кэшируем)
        ctx = _CHAT_CACHE.get(chat_id)
        if not ctx:
            info = await self.yandex.get_chat_by_id(business_id, chat_id)
            r = info.get("result", {})
            context = r.get("context") or {}
            customer = (context.get("customer") or {}).get("name") or "Покупатель"
            order_id = context.get("orderId") or r.get("orderId")
            ctx = {"customer_name": customer, "order_id": order_id}
            _CHAT_CACHE[chat_id] = ctx

        # 2. Данные заказа (тянем каждый раз)
        od = await _load_order_data(ctx.get("order_id"))

        # 3. Формируем payload для CRM
        payload = {
            "marketplace": marketplace,
            "chat_id": str(chat_id),
            "external_chat_id": str(chat_id),
            "customer_name": ctx["customer_name"],
            "folder": "Приоритет",
            
            # 🔥 ВКЛЮЧАЕМ СОЗДАНИЕ СИСТЕМНОГО СООБЩЕНИЯ
            "create_system_message": True,
            
            # 🔥 ЗАПОЛНЯЕМ custom_data. Если данных нет — строго пустая строка, как просили.
            "custom_data": {
                "task_number": str(ctx.get("order_id")) if ctx.get("order_id") else "",
                "wb_article": od.get("product_article") or "",  # Используем артикул Яндекса
                "username": ctx.get("customer_name") or "",
                "telegram_id": "",  # У Яндекса этого нет
                "auto_delivery_status": "код выдан" if od.get("code") else "ожидание кода",
                "account": "",      # У Яндекса этого нет
                "failure_reason": "", # У Яндекса этого нет
                "auto_delivery_request_id": "", # У Яндекса этого нет
                "error_id": "",     # У Яндекса этого нет
                "summary_message": f"Интеграция с Яндекс Маркет. Заказ: {ctx.get('order_id', 'неизвестно')}" if ctx.get("order_id") else "Интеграция с Яндекс Маркет"
            }
        }

        # Товар: реальное название из заказа, иначе заглушка
        if od.get("product_name"):
            payload["product_name"] = od["product_name"]
        elif ctx.get("order_id"):
            payload["product_name"] = f"Заказ #{ctx['order_id']}"

        # Новые поля: артикул, цена, код (на верхнем уровне тоже полезно иметь)
        if od.get("product_article"):
            payload["product_article"] = od["product_article"]
        if od.get("product_price") is not None:
            payload["product_price"] = od["product_price"]
        if od.get("code"):
            payload["code"] = od["code"]

        res = await self.crm.create_chat(payload)  # идемпотентно: create или update
        return res, marketplace

    async def handle_chat_created(self, business_id: str, chat_id: int) -> dict:
        res, mp = await self._ensure_crm_chat(business_id, chat_id)
        logger.info(f"[ChatBridge] ✅ CHAT_CREATED chat={chat_id} -> CRM {res.get('chat_id')}")
        return {"success": True, "crm_chat_id": res.get("chat_id")}

    async def handle_message_sent(self, business_id: str, chat_id: int, message_id) -> dict:
        _, mp = await self._ensure_crm_chat(business_id, chat_id)
        try:
            mid = int(message_id)
        except (TypeError, ValueError):
            mid = 0

        if mid > 0:
            raw = await self.yandex.get_message(business_id, chat_id, mid)
            msgs = [raw.get("result", {})]
        else:
            hist = await self.yandex.get_chat_history(business_id, chat_id, limit=20)
            msgs = hist.get("result", {}).get("messages", [])

        text_batch, media_sent, failed = [], 0, 0

        for m in msgs:
            sender = (m.get("sender") or "").upper()
            crm_sender = "manager" if sender == "PARTNER" else (
                "customer" if sender == "CUSTOMER" else "system"
            )
            ext = str(m.get("messageId") or message_id or "")
            base_text = (m.get("message") or "").strip()
            atts = _extract_attachments(m)

            common = {
                "marketplace": mp,
                "external_chat_id": str(chat_id),
                "sender": crm_sender,
                "sent_at": m.get("createdAt"),
            }

            # --- чистый текст → батч (CRM дедупит по external_message_id) ---
            if not atts:
                if base_text:
                    text_batch.append({**common, "text": base_text[:CRM_TEXT_MAX],
                                       "external_message_id": ext})
                continue

            logger.info(f"[ChatBridge] 🖼 {ext}: {len(atts)} вложений от {crm_sender}")

            # --- каждый файл отдельным запросом ---
            for i, a in enumerate(atts, 1):
                ext_id = f"{ext}_a{i}"
                # подпись: для manager пустой текст = потеря файла по дедупу!
                caption = base_text if (i == 1 and base_text) else f"📎 {a['name']}"
                if crm_sender == "manager" and not caption:
                    caption = f"📎 {a['name']}"

                got = await _download_media(a["url"], business_id)
                if not got:
                    failed += 1
                    text_batch.append({**common, "text": f"📎 {a['name']}: {a['url']}"[:CRM_TEXT_MAX],
                                       "external_message_id": ext_id})
                    continue

                content, http_ct = got
                kind, mime, fname = _sniff_media(a["name"], content, http_ct)
                if not kind:
                    logger.warning(f"[ChatBridge] ⚠️ тип не определён ({http_ct}) → ссылкой")
                    failed += 1
                    text_batch.append({**common, "text": f"📎 {a['name']}: {a['url']}"[:CRM_TEXT_MAX],
                                       "external_message_id": ext_id})
                    continue

                try:
                    r = await self.crm.add_message_with_media(
                        {**common, "text": caption[:CRM_TEXT_MAX], "external_message_id": ext_id},
                        kind=kind, filename=fname, content=content, mime=mime,
                    )
                    url_saved = r.get("image_url") or r.get("video_url")
                    if url_saved:
                        media_sent += 1
                        logger.info(f"[ChatBridge] ✅ {kind} сохранён: {url_saved}")
                    else:
                        failed += 1
                        logger.error(f"[ChatBridge] ❌ CRM не вернул url файла: {r}")
                except Exception as e:
                    failed += 1
                    logger.error(f"[ChatBridge] ❌ upload {ext_id}: {e}")
                    text_batch.append({**common, "text": f"📎 {a['name']}: {a['url']}"[:CRM_TEXT_MAX],
                                       "external_message_id": f"{ext_id}_fb"})

        created = 0
        for i in range(0, len(text_batch), CRM_BATCH_MAX):
            chunk = text_batch[i:i + CRM_BATCH_MAX]
            try:
                r = await self.crm.add_messages_batch(chunk)
                st = r.get("stats", {})
                created += st.get("created", 0)
                logger.info(f"[ChatBridge] 📤 batch {len(chunk)}: {st}")
            except Exception as e:
                logger.error(f"[ChatBridge] ❌ batch failed: {e}")

        return {"success": True, "text_created": created,
                "media_saved": media_sent, "media_failed": failed}

    async def process_outgoing_messages(self, session, crm_marketplace_name: str, business_id: str) -> dict:
        tasks = (await self.crm.get_pending_tasks(crm_marketplace_name, 50)).get("tasks", [])
        logger.info(f"[ChatBridge] 📤 {crm_marketplace_name}: {len(tasks)} pending")
        processed = errors = deferred = 0

        for t in tasks:
            chat, msg = t.get("chat", {}), t.get("message", {})
            task_id = t.get("task_id")
            ext = chat.get("external_chat_id")
            text = (msg.get("text") or "").strip()
            media_name = msg.get("image") or msg.get("video") or ""

            if not ext:
                errors += 1
                await self._fail(task_id, "no external_chat_id")
                continue
            if not text and not media_name:
                errors += 1
                await self._fail(task_id, "empty message: ни текста, ни медиа")
                continue

            sent_something = False
            try:
                # 1. Медиа первым: если упадёт — ничего не ушло, ретрай чистый
                if media_name:
                    got = await _download_crm_media(media_name)
                    if not got:
                        raise ValueError(f"не удалось скачать медиа: {media_name}")
                    content, filename = got
                    if len(content) > YANDEX_FILE_MAX:
                        raise ValueError(f"файл {len(content)} байт > лимита Яндекса 5 МБ ({filename})")
                    mime = mimetypes.guess_type(filename)[0] or "application/octet-stream"
                    await self.yandex.send_chat_file(business_id, ext, filename, content, mime)
                    sent_something = True
                    await asyncio.sleep(0.4)   # лимит 1000 req/hour на file/send

                # 2. Потом текст
                if text:
                    await self.yandex.send_chat_message(business_id, ext, text)
                    sent_something = True

                await self.crm.update_task_status({"task_id": task_id, "status": "sent"})
                processed += 1

            except Exception as e:
                if _is_temporary_error(e) and not sent_something:
                    deferred += 1
                    logger.warning(f"[ChatBridge] ⏳ task {task_id} отложена (временная): {e}")
                    continue   # оставляем pending → следующий тик повторит

                if sent_something:
                    # часть уже ушла: failed вызовет дубль при ретрае
                    logger.error(f"[ChatBridge] ⚠️ task {task_id} частично отправлена → sent: {e}")
                    await self._fail(task_id, f"частично: {e}", status="sent")
                    processed += 1
                else:
                    errors += 1
                    logger.error(f"[ChatBridge] ❌ outgoing task {task_id}: {e}")
                    await self._fail(task_id, str(e))

            await asyncio.sleep(0.3)

        return {"processed": processed, "errors": errors, "deferred": deferred}

    async def _fail(self, task_id, error_message: str, status: str = "failed"):
        try:
            await self.crm.update_task_status({
                "task_id": task_id,
                "status": status,
                "error_message": str(error_message)[:500],
            })
        except Exception:
            pass
