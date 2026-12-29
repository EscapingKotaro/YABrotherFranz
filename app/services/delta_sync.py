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
HIDE_GUARD_PCT = 20      # гасим больше 20% витрины → нужен force=True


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


async def run_delta(channel_id: int, apply: bool = False, hide_mode: str = "off",
                    revive: bool = False, force: bool = False, limit_new: int = 0) -> dict:
    """
    hide_mode: off | lost | orphans | all
    apply=False → только план, ничего не пишет.
    """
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
        hidden = {k for k, l in db.items() if l.status == "hidden"}

        price_changes, new_slots, lost, revive_list = [], [], [], []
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
                elif sku in hidden:
                    revive_list.append(sku)
                elif str(db[sku].reported_price_amount) != amount:
                    price_changes.append((sku, amount, cur))
            nxt = resp.get("next_cursor")
            if not nxt or nxt in seen_cur or not slots:
                break
            seen_cur.add(nxt)
            cursor = nxt

        orphans = sorted(published - seen)
        if hide_mode == "lost":
            to_hide = sorted(set(lost))
        elif hide_mode == "orphans":
            to_hide = orphans
        elif hide_mode == "all":
            to_hide = sorted(set(lost) | set(orphans))
        else:
            to_hide = []

        guard_pct = round(len(to_hide) * 100 / max(len(published), 1), 1)
        blocked = bool(to_hide) and guard_pct > HIDE_GUARD_PCT and not force

        stats = {"channel": channel_id, "pages": page, "published": len(published),
                 "price_changed": len(price_changes), "new": len(new_slots),
                 "lost_flag": len(lost), "orphans": len(orphans),
                 "to_hide": len(to_hide), "hide_pct": guard_pct, "hide_blocked": blocked,
                 "revive": len(revive_list) if revive else 0,
                 "prices_applied": 0, "created": 0, "hidden": 0, "revived": 0, "errors": 0}
        logger.info(f"[Delta] apply={apply} hide_mode={hide_mode} force={force} | {stats}")

        if not apply:
            for sku in to_hide[:20]:
                why = "lost_flag" if sku in set(lost) else "orphan"
                logger.info(f"[Delta] 🙈 план: {sku} [{why}]")
            for slot in new_slots[:20]:
                logger.info(f"[Delta] 🆕 план: {svc._gen_external_id(slot)}")
            for sku in revive_list[:20]:
                logger.info(f"[Delta] ♻️ план: {sku}")
            if blocked:
                logger.warning(f"[Delta] 🛡 ГАШЕНИЕ ЗАБЛОКИРОВАНО: {guard_pct}% витрины > {HIDE_GUARD_PCT}%. Нужен force=True")
            return stats

        # 1. ЦЕНЫ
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

        # 2. НОВЫЕ
        todo = new_slots[:limit_new] if limit_new else new_slots
        for slot in todo:
            try:
                await svc._create_listing(session, channel_id, slot)
                stats["created"] += 1
            except Exception as e:
                stats["errors"] += 1
                logger.error(f"[Delta] ❌ create {slot.get('id')}: {e}")
                await session.rollback()

        # 3. ВОЗВРАТ (снова готовы у Амана)
        if revive and revive_list:
            try:
                await yandex.unhide_offers(campaign_id, revive_list)
                for sku in revive_list:
                    db[sku].status = "published"
                await session.commit()
                stats["revived"] = len(revive_list)
                logger.info(f"[Delta] ♻️ revived {len(revive_list)}")
            except Exception as e:
                stats["errors"] += 1
                logger.error(f"[Delta] ❌ revive: {e}")
                await session.rollback()

        # 4. ГАШЕНИЕ
        if to_hide and not blocked:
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
        elif blocked:
            logger.warning(f"[Delta] 🛡 hide пропущен ({guard_pct}% > {HIDE_GUARD_PCT}%)")

        st = (await session.execute(
            select(SyncState).where(SyncState.channel_id == channel_id)
        )).scalar_one_or_none()
        if st:
            st.last_sync_at = datetime.now(timezone.utc)
            await session.commit()

        logger.info(f"[Delta] 🏁 {stats}")
        return stats