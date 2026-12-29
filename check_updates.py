#!/usr/bin/env python3
"""
Dry-run детектор изменений Аман → наша БД. ТОЛЬКО ЧТЕНИЕ.
Ничего не пишет ни в Яндекс, ни в БД, репорты Аману не отправляет.

  python check_updates.py                      # полный проход
  python check_updates.py --pages 3            # быстро, но орфаны недостоверны
  python check_updates.py --all-slots          # включая неготовые слоты
  python check_updates.py --json /code/report.json
"""
import argparse
import asyncio
import json
import logging
from collections import Counter, defaultdict

from sqlalchemy import select

from app.database import async_session_factory
from app.models.catalog import Listing
from app.services.clients.factory import get_cndk_client
from app.services.catalog_sync import CatalogSyncService, BAD_INTENTS

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
logger = logging.getLogger(__name__)

OUR_PREFIX = "cndk-"


def slot_verdict(slot: dict) -> tuple[bool, str]:
    """(готов_к_заливке, причина_если_нет)"""
    if slot.get("withdraw"):
        return False, "withdraw=True"
    if not slot.get("publish", False):
        return False, "publish=False"
    if slot.get("intent_reason") in BAD_INTENTS:
        return False, f"intent={slot.get('intent_reason')}"
    if not slot.get("target"):
        return False, "нет цены (target)"
    if slot.get("reason"):
        return False, f"reason={slot.get('reason')}"
    pres = slot.get("presentation") or {}
    if pres.get("reason"):
        return False, f"presentation.reason={pres.get('reason')}"
    if not pres.get("title"):
        return False, "нет title"
    if not (pres.get("gallery") or []):
        return False, "нет картинок"
    return True, ""


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--channel-id", type=int, default=15)
    ap.add_argument("--pages", type=int, default=0, help="0 = весь каталог")
    ap.add_argument("--all-slots", action="store_true", help="publishing_or_covered=False")
    ap.add_argument("--json", metavar="PATH", help="сохранить отчёт для последующего применения")
    ap.add_argument("--show", type=int, default=15, help="сколько примеров печатать")
    args = ap.parse_args()

    cndk = get_cndk_client()
    svc = CatalogSyncService()

    # ---------- 1. Наша БД ----------
    async with async_session_factory() as s:
        rows = (await s.execute(
            select(Listing.external_id, Listing.reported_price_amount, Listing.status)
            .where(Listing.external_id.like(f"{OUR_PREFIX}%"))
        )).all()
    db = {r[0]: {"price": r[1], "status": r[2]} for r in rows}
    db_published = {k for k, v in db.items() if v["status"] == "published"}
    logger.info(f"📦 В БД: {len(db)} листингов, из них published: {len(db_published)}")

    # ---------- 2. Проход по Аману ----------
    seen_skus = set()
    sku_collisions = defaultdict(list)
    price_changed, lost_flag, brand_new, unchanged = [], [], [], 0
    not_ready_reasons = Counter()
    cursor, seen_cursors, page = None, set(), 0

    logger.info(f"🔍 Сканирую канал {args.channel_id} (all_slots={args.all_slots})...")
    while True:
        page += 1
        try:
            resp = await cndk.get_slots(
                channel_id=args.channel_id, cursor=cursor, wait=0,
                presentation=True,
                publishing_or_covered=not args.all_slots,
            )
        except Exception as e:
            logger.error(f"❌ Ошибка чтения стр. {page}: {e}")
            break

        slots = resp.get("slots", [])
        for slot in slots:
            sku = svc._gen_external_id(slot)
            seen_skus.add(sku)
            sku_collisions[sku].append(slot.get("id"))

            ready, reason = slot_verdict(slot)
            target = slot.get("target") or {}
            aman_price = target.get("amount")

            if not ready:
                not_ready_reasons[reason] += 1
                if sku in db_published:
                    lost_flag.append({"sku": sku, "slot_id": slot.get("id"),
                                      "reason": reason, "name": slot.get("product_name")})
                continue

            if sku not in db:
                brand_new.append({"sku": sku, "slot_id": slot.get("id"),
                                  "price": aman_price, "name": slot.get("product_name")})
            elif str(db[sku]["price"]) != str(aman_price):
                price_changed.append({"sku": sku, "slot_id": slot.get("id"),
                                      "was": db[sku]["price"], "now": aman_price})
            else:
                unchanged += 1

        if page % 10 == 0:
            logger.info(f"  стр. {page}: слотов {len(seen_skus)}, цен изменилось {len(price_changed)}")

        nxt = resp.get("next_cursor")
        if not nxt or nxt in seen_cursors or not slots:
            break
        if args.pages and page >= args.pages:
            logger.warning(f"⚠️ Остановлено на {args.pages} страницах — орфаны НЕдостоверны")
            break
        seen_cursors.add(nxt)
        cursor = nxt

    full_scan = not args.pages
    orphans = sorted(db_published - seen_skus) if full_scan else []
    collisions = {k: v for k, v in sku_collisions.items() if len(v) > 1}

    # ---------- 3. Отчёт ----------
    print(f"\n{'='*72}")
    print(f"📊 ИЗМЕНЕНИЯ АМАН → БД  (канал {args.channel_id}, страниц {page})")
    print(f"{'='*72}")
    print(f"  💰 Цена поменялась:              {len(price_changed)}")
    print(f"  🚫 Потеряли флаг «к заливке»:    {len(lost_flag)}")
    print(f"  🆕 Новые товары:                 {len(brand_new)}")
    print(f"  ✅ Без изменений:                {unchanged}")
    if full_scan:
        print(f"  👻 Орфаны (в БД published, нет у Амана): {len(orphans)}")
    else:
        print(f"  👻 Орфаны: не считаю (нужен полный проход)")
    print(f"  ⚠️ Коллизии SKU (несколько слотов → 1 SKU): {len(collisions)}")

    if not_ready_reasons:
        print(f"\n🚫 Почему слоты не готовы (всего {sum(not_ready_reasons.values())}):")
        for r, c in not_ready_reasons.most_common():
            print(f"   {r:45s} → {c}")

    if price_changed:
        up = sum(1 for p in price_changed if float(p["now"]) > float(p["was"]))
        down = len(price_changed) - up
        print(f"\n💰 ЦЕНЫ: вверх {up}, вниз {down}. Примеры:")
        for p in price_changed[:args.show]:
            arrow = "↑" if float(p["now"]) > float(p["was"]) else "↓"
            print(f"   {arrow} {p['sku']}: {p['was']} → {p['now']}")

    if lost_flag:
        print(f"\n🚫 ПОТЕРЯЛИ ФЛАГ (продаются у нас, но Аман снял). Примеры:")
        for p in lost_flag[:args.show]:
            print(f"   • {p['sku']}  [{p['reason']}]")

    if brand_new:
        print(f"\n🆕 НОВЫЕ. Примеры:")
        for p in brand_new[:args.show]:
            print(f"   + {p['sku']}  ({p['price']} RUB)")

    if orphans:
        print(f"\n👻 ОРФАНЫ. Примеры:")
        for sku in orphans[:args.show]:
            print(f"   ? {sku}")

    if collisions:
        print(f"\n⚠️ КОЛЛИЗИИ SKU:")
        for sku, ids in list(collisions.items())[:args.show]:
            print(f"   {sku} ← слоты {ids}")

    if args.json:
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump({
                "channel_id": args.channel_id, "full_scan": full_scan,
                "price_changed": price_changed, "lost_flag": lost_flag,
                "new": brand_new, "orphans": orphans,
                "collisions": collisions,
            }, f, ensure_ascii=False, indent=2)
        print(f"\n💾 Отчёт сохранён: {args.json}")

    print(f"\n{'='*72}")
    print("🅿️ DRY-RUN: ничего не отправлено ни в Яндекс, ни в Аман.")
    print(f"{'='*72}\n")


if __name__ == "__main__":
    asyncio.run(main())