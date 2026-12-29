import logging
import os
from datetime import datetime, timezone
from sqlalchemy import select

from app.config import settings
from app.database import async_session_factory
from app.models.catalog import Listing, SyncState
from app.services.clients.factory import get_cndk_client, get_yandex_client
from app.services.catalog_sync import CatalogSyncService, BAD_INTENTS

logger = logging.getLogger(__name__)
PRICE_BATCH = 500


def _ready(slot: dict) -> bool:
    if slot.get("withdraw") or not slot.get("publish"):
        return False
    if slot.get("intent_reason") in BAD_INTENTS or slot.get("reason"):
        return False
    if not slot.get("target"):
        return False
    pres = slot.get("presentation") or {}
    if pres.get("reason") or not pres.get("title") or not (pres.get("gallery") or []):
        return False
    return True


async def run_delta(channel_id: int, apply: bool = False,
                    apply_hide: bool = False, limit_new: int = 0) -> dict:
    cndk, yandex = get_cndk_client(), get_yandex_client()
    svc = CatalogSyncService()
    acc = settings.yandex_accounts[0]
    business_id, campaign_id = acc.business_id, acc.campaign_id

    async with async_session_factory() as session:
        rows = (await session.execute(
            select(Listing).where(Listing.external_id.like("cndk-%"))
        )).scalars().all()
        db = {l.external_id: l for l in rows}
        published = {k for k, l in db.items() if l.status == "published"}

        price_changes, new_slots, lost = [], [], []
        seen, cursor, seen_cur, page = set(), None, set(), 0

        while True:
            page += 1
            try:
                resp = await cndk.get_slots(channel_id=channel_id, cursor=cursor, wait=0,
                                            presentation=True, publishing_or_covered=True)
            except Exception as e:
                logger.error(f"[Delta] ❌ scan page {page}: {e}")
                break
            slots = resp.get("slots", [])
            for slot in slots:
                sku = svc._gen_external_id(slot)
                seen.add(sku)
                if not _ready(slot):
                    if sku in published:
                        lost.append(sku)
                    continue
                amount = str(slot["target"].get("amount"))
                cur = slot["target"].get("currency", "RUB")
                if sku not in db:
                    new_slots.append(slot)
                elif str(db[sku].reported_price_amount) != amount:
                    price_changes.append((sku, amount, cur))
            nxt = resp.get("next_cursor")
            if not nxt or nxt in seen_cur or not slots:
                break
            seen_cur.add(nxt)
            cursor = nxt

        orphans = sorted(published - seen)
        to_hide = sorted(set(lost) | set(orphans))
        stats = {"channel": channel_id, "pages": page, "price_changed": len(price_changes),
                 "new": len(new_slots), "lost_flag": len(lost), "orphans": len(orphans),
                 "prices_applied": 0, "created": 0, "hidden": 0, "errors": 0}
        logger.info(f"[Delta] apply={apply} hide={apply_hide} | {stats}")
        if not apply:
            return stats

        # 1. ЦЕНЫ — батчами по 500
        for i in range(0, len(price_changes), PRICE_BATCH):
            batch = price_changes[i:i + PRICE_BATCH]
            payload = [{"offerId": s, "price": {"value": float(a),
                        "currencyId": "RUR" if c == "RUB" else c}} for s, a, c in batch]
            try:
                await yandex.update_prices(business_id, payload)
                for s, a, c in batch:
                    db[s].reported_price_amount = a
                    db[s].reported_price_currency = c
                await session.commit()
                stats["prices_applied"] += len(batch)
                logger.info(f"[Delta] 💰 {stats['prices_applied']}/{len(price_changes)}")
            except Exception as e:
                stats["errors"] += 1
                logger.error(f"[Delta] ❌ price batch: {e}")
                await session.rollback()

        # 2. НОВЫЕ — полный create (обычно 0-2 шт)
        todo = new_slots[:limit_new] if limit_new else new_slots
        for slot in todo:
            try:
                await svc._create_listing(session, channel_id, slot)
                stats["created"] += 1
            except Exception as e:
                stats["errors"] += 1
                logger.error(f"[Delta] ❌ create {slot.get('id')}: {e}")
                await session.rollback()

        # 3. СКРЫТИЕ — только с явным флагом
        if apply_hide and to_hide:
            try:
                await yandex.hide_offers(campaign_id, to_hide)
                for sku in to_hide:
                    if sku in db:
                        db[sku].status = "hidden"
                await session.commit()
                stats["hidden"] = len(to_hide)
                logger.info(f"[Delta] 🙈 hidden {len(to_hide)}")
            except Exception as e:
                stats["errors"] += 1
                logger.error(f"[Delta] ❌ hide: {e}")
                await session.rollback()

        st = (await session.execute(
            select(SyncState).where(SyncState.channel_id == channel_id)
        )).scalar_one_or_none()
        if st:
            st.last_sync_at = datetime.now(timezone.utc)
            await session.commit()

        logger.info(f"[Delta] 🏁 {stats}")
        return stats