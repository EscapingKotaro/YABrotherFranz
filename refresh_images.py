#!/usr/bin/env python3
"""
Перезалив картинок в Яндексе: чистая галерея из CNDK (автопостинг), БЕЗ шаблонных.

  --verify SKU                 показать текущее состояние товара в Яндексе
  --dry-run                    только план, ничего не отправляем
  --limit 1 --yes              тест на одном товаре
  --yes                        полный прогон
  --source db                  брать из локальной БД (шаблоны вырезаются фильтром)
  --keep-templates             не вырезать шаблонные картинки
  --full                       отправлять оффер целиком (если частичный апдейт стирает поля)
"""
import argparse
import asyncio
import logging

from app.config import settings
from app.services.clients.factory import get_cndk_client, get_yandex_client
from app.services.catalog_sync import CatalogSyncService, BAD_INTENTS

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
logger = logging.getLogger(__name__)

OUR_PREFIX = "cndk-"
CATEGORY_FALLBACK = 70301474      # "Видеоигры в электронном формате"
BATCH_SIZE = 100
MAX_PICTURES = 30
TEMPLATE_MARKER = "avatars.mds.yandex.net"   # CDN Яндекса = шаблонные; CNDK лежит на r2.dev


def auth_headers(client, account) -> dict:
    if hasattr(client, "_get_headers"):
        try:
            return client._get_headers(account)
        except Exception:
            pass
    return {"Api-Key": account.api_key, "Content-Type": "application/json"}


def clean_urls(raw, strip_templates: bool) -> list[str]:
    """Достаёт URL, дедуплицирует с сохранением порядка, режет шаблоны и лимит."""
    urls = []
    for item in raw or []:
        url = item.get("url") if isinstance(item, dict) else item
        if not url or not isinstance(url, str):
            continue
        if strip_templates and TEMPLATE_MARKER in url:
            continue
        if url not in urls:
            urls.append(url)
    return urls[:MAX_PICTURES]


# ---------------------------------------------------------------- CNDK
async def collect_from_cndk(cndk, sync_svc, channel_ids: list[int], strip_templates: bool) -> dict:
    """{sku: [url, ...]} — чистая галерея автопостинга."""
    gallery = {}
    for channel_id in channel_ids:
        cursor, seen, page = None, set(), 0
        while True:
            page += 1
            try:
                resp = await cndk.get_slots(
                    channel_id=channel_id, cursor=cursor, wait=0,
                    presentation=True, publishing_or_covered=True,
                )
            except Exception as e:
                logger.error(f"❌ CNDK канал {channel_id}, стр. {page}: {e}")
                break

            slots = resp.get("slots", [])
            for slot in slots:
                if not slot.get("publish", False):
                    continue
                if slot.get("intent_reason") in BAD_INTENTS:
                    continue
                pics = clean_urls((slot.get("presentation") or {}).get("gallery"), strip_templates)
                if pics:
                    gallery[sync_svc._gen_external_id(slot)] = pics

            if page % 10 == 0:
                logger.info(f"  CNDK ch{channel_id} стр.{page}: SKU с картинками {len(gallery)}")

            nxt = resp.get("next_cursor")
            if not nxt or nxt in seen or not slots:
                break
            seen.add(nxt)
            cursor = nxt
    return gallery


# ---------------------------------------------------------------- DB
async def collect_from_db(strip_templates: bool) -> dict:
    from sqlalchemy import select
    from app.database import async_session_factory
    from app.models.catalog import Listing

    gallery = {}
    async with async_session_factory() as session:
        rows = (await session.execute(
            select(Listing.external_id, Listing.presentation_images).where(
                Listing.external_id.like(f"{OUR_PREFIX}%"),
                Listing.status == "published",
                Listing.presentation_images.isnot(None),
            )
        )).all()
    for sku, raw in rows:
        pics = clean_urls(raw, strip_templates)
        if pics:
            gallery[sku] = pics
    return gallery


# ---------------------------------------------------------------- Яндекс
async def collect_offers(yandex, business_id: str) -> dict:
    """{offerId: offer_dict} — один проход, берём реальную категорию."""
    offers, empty_cat = {}, []
    page_token, seen, page = None, set(), 0
    while True:
        page += 1
        try:
            resp = await yandex.get_offer_mappings(
                business_id=business_id, limit=200, page_token=page_token
            )
        except Exception as e:
            logger.error(f"❌ Яндекс стр. {page}: {e}")
            break

        result = resp.get("result", {})
        for m in result.get("offerMappings", []):
            offer = m.get("offer") or {}
            oid = offer.get("offerId") or ""
            if not oid.startswith(OUR_PREFIX):
                continue
            if not offer.get("marketCategoryId"):
                empty_cat.append(oid)
            offers[oid] = offer

        if page % 10 == 0:
            logger.info(f"  Яндекс стр.{page}: наших SKU {len(offers)}")

        nxt = result.get("paging", {}).get("nextPageToken")
        if not nxt or nxt in seen:
            break
        seen.add(nxt)
        page_token = nxt

    if empty_cat:
        logger.warning(f"⚠️ У {len(empty_cat)} товаров категория пустая → подставим {CATEGORY_FALLBACK}")
    return offers


def build_mapping(offer: dict, pics: list[str], full: bool) -> dict:
    category = offer.get("marketCategoryId") or CATEGORY_FALLBACK
    if full:
        payload = dict(offer)
        payload["marketCategoryId"] = category
        payload["pictures"] = pics
        return {"offer": payload}
    return {"offer": {
        "offerId": offer["offerId"],
        "marketCategoryId": category,   # обязательно, иначе EMPTY_MARKET_CATEGORY
        "pictures": pics,
    }}


async def verify(yandex, business_id, account, sku):
    resp = await yandex.client.post(
        f"/v2/businesses/{business_id}/offer-mappings",
        json={"offerIds": [sku]},
        headers=auth_headers(yandex, account),
    )
    resp.raise_for_status()
    mappings = resp.json().get("result", {}).get("offerMappings", [])
    if not mappings:
        logger.error(f"❌ {sku} не найден в Яндексе")
        return
    offer = mappings[0].get("offer", {})
    pics = offer.get("pictures") or []
    logger.info(f"📦 {sku} | cat={offer.get('marketCategoryId')} | name={offer.get('name')}")
    logger.info(f"   description: {len(offer.get('description') or '')} симв. | картинок: {len(pics)}")
    for i, u in enumerate(pics, 1):
        mark = "ШАБЛОН" if TEMPLATE_MARKER in u else "cndk"
        logger.info(f"   {i:2d}. [{mark}] {u}")


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--source", choices=["cndk", "db"], default="cndk")
    ap.add_argument("--channel-id", type=int, action="append", help="можно несколько раз; по умолчанию все из get_me")
    ap.add_argument("--keep-templates", action="store_true")
    ap.add_argument("--full", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--yes", action="store_true")
    ap.add_argument("--verify", metavar="SKU")
    args = ap.parse_args()

    account = settings.yandex_accounts[0]
    business_id = account.business_id
    yandex = get_yandex_client()
    strip_tpl = not args.keep_templates

    if args.verify:
        await verify(yandex, business_id, account, args.verify)
        return

    # 1. Источник картинок
    if args.source == "cndk":
        cndk = get_cndk_client()
        sync_svc = CatalogSyncService()
        channel_ids = args.channel_id
        if not channel_ids:
            me = await cndk.get_me()
            channel_ids = [ch["id"] for ch in me.get("channels", [])]
        logger.info(f"🔍 Тяну галерею из CNDK, каналы: {channel_ids}")
        gallery = await collect_from_cndk(cndk, sync_svc, channel_ids, strip_tpl)
    else:
        logger.info("🔍 Тяну галерею из локальной БД")
        gallery = await collect_from_db(strip_tpl)

    logger.info(f"🖼 SKU с картинками: {len(gallery)} (шаблоны {'оставлены' if not strip_tpl else 'вырезаны'})")
    if not gallery:
        logger.warning("⚠️ Нечего заливать.")
        return

    # 2. Яндекс
    logger.info(f"🔍 Читаю каталог Яндекса (business_id={business_id})...")
    offers = await collect_offers(yandex, business_id)

    matched = sorted(set(gallery) & set(offers))
    missing = sorted(set(gallery) - set(offers))
    logger.info(f"✅ Сматчилось: {len(matched)} | ⚠️ нет в Яндексе: {len(missing)}")
    for sku in missing[:10]:
        logger.warning(f"   • нет в Яндексе: {sku}")

    if not matched:
        return
    if args.limit:
        matched = matched[:args.limit]

    if args.dry_run:
        for sku in matched[:10]:
            logger.info(f"   • {sku}: {len(gallery[sku])} картинок, cat={offers[sku].get('marketCategoryId') or CATEGORY_FALLBACK}")
        logger.info("🅿️ dry-run: ничего не отправлено.")
        return

    if not args.yes:
        try:
            if input(f"Перезалить картинки для {len(matched)} товаров? (yes/no): ").strip().lower() != "yes":
                logger.info("❌ Отменено.")
                return
        except EOFError:
            logger.error("❌ Нет TTY — запусти с --yes.")
            return

    ok, failed, warned, skipped = 0, 0, 0, 0
    total_batches = (len(matched) + BATCH_SIZE - 1) // BATCH_SIZE

    for i in range(0, len(matched), BATCH_SIZE):
        batch = matched[i:i + BATCH_SIZE]
        num = i // BATCH_SIZE + 1
        mappings = []
        for sku in batch:
            pics = gallery[sku]
            if not pics:                      # 🔥 пустой массив сотрёт галерею — не отправляем
                skipped += 1
                continue
            mappings.append(build_mapping(offers[sku], pics, args.full))

        if not mappings:
            continue
        logger.info(f"🚀 Пачка {num}/{total_batches} ({len(mappings)} шт.)...")

        try:
            result = await yandex.update_offer_mappings(business_id, mappings)
        except Exception as e:
            failed += len(mappings)
            logger.error(f"   ❌ Исключение: {e}")
            await asyncio.sleep(1.5)
            continue

        bad = set()
        for r in result.get("results", []) or []:
            oid = r.get("offerId")
            if r.get("errors"):
                bad.add(oid)
                logger.error(f"   ❌ {oid}: {r['errors']}")
            elif r.get("warnings"):
                warned += 1
                if warned <= 10:
                    logger.warning(f"   ⚠️ {oid}: {[w.get('type') for w in r['warnings']]}")

        ok += len(mappings) - len(bad)
        failed += len(bad)
        logger.info(f"   ✅ {len(mappings) - len(bad)}/{len(mappings)} применено")
        await asyncio.sleep(1.5)

    logger.info(f"🏁 Применено {ok}, ошибок {failed}, warnings {warned}, пропущено (0 картинок) {skipped}")


if __name__ == "__main__":
    asyncio.run(main())
