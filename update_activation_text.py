#!/usr/bin/env python3
"""
Массовое обновление инструкции по активации (parameterId 16382542) для товаров cndk-*.

Примеры:
  python update_activation_text.py --verify cndk-ps5-p3-Watch_Dogs_2-Deluxe_Edition
  python update_activation_text.py --limit 1 --yes          # тест на 1 товаре
  python update_activation_text.py --dry-run                # ничего не отправляем
  python update_activation_text.py --yes                    # полный прогон
  python update_activation_text.py --yes --full             # оффер целиком (если_partial стирает поля)
"""
import argparse
import asyncio
import logging

from app.services.clients.factory import get_yandex_client
from app.config import settings

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
logger = logging.getLogger(__name__)

NEW_ACTIVATION_TEXT = (
    "После оплаты вам придет электронный код подтверждения на указанный email и ссылка на страницу для активации. "
    "После активации кода вы сможете установить игру на вашей консоли. "
    "Для отдельных позиций может быть необходима ручная обработка - осуществляем техподдержку ежедневно, с 9:00 до 23:00 МСК."
)

CATEGORY_FALLBACK = 70301474   # "Видеоигры в электронном формате"
PARAMETER_ID = 16382542        # Инструкция по активации (TEXT, maxLength 3000)
BATCH_SIZE = 100
OUR_PREFIX = "cndk-"
PAGE_LIMIT = 200


async def collect_offers(client, business_id: str) -> dict:
    """Один проход по каталогу. Возвращает {offerId: offer_dict}."""
    offers, empty_category = {}, []
    page_token, seen, page = None, set(), 0

    while True:
        page += 1
        try:
            resp = await client.get_offer_mappings(
                business_id=business_id, limit=PAGE_LIMIT, page_token=page_token
            )
        except Exception as e:
            logger.error(f"❌ Ошибка чтения каталога (стр. {page}): {e}")
            break

        result = resp.get("result", {})
        for m in result.get("offerMappings", []):
            offer = m.get("offer") or {}
            oid = offer.get("offerId") or ""
            if not oid.startswith(OUR_PREFIX):
                continue
            if not offer.get("marketCategoryId"):
                empty_category.append(oid)
            offers[oid] = offer

        if page % 10 == 0:
            logger.info(f"  стр. {page}: наших товаров {len(offers)}")

        nxt = result.get("paging", {}).get("nextPageToken")
        if not nxt or nxt in seen:
            break
        seen.add(nxt)
        page_token = nxt

    if empty_category:
        logger.warning(f"⚠️ У {len(empty_category)} товаров категория ПУСТАЯ → подставим {CATEGORY_FALLBACK}")
        for oid in empty_category[:10]:
            logger.warning(f"   • {oid}")

    return offers


def build_mapping(offer: dict, full: bool) -> dict:
    category = offer.get("marketCategoryId") or CATEGORY_FALLBACK
    new_param = {"parameterId": PARAMETER_ID, "value": NEW_ACTIVATION_TEXT}

    if full:
        payload = dict(offer)                      # копия всего оффера как есть
        payload["marketCategoryId"] = category
        params = [p for p in (payload.get("parameterValues") or [])
                  if p.get("parameterId") != PARAMETER_ID]
        params.append(new_param)
        payload["parameterValues"] = params
        return {"offer": payload}

    return {"offer": {
        "offerId": offer["offerId"],
        "marketCategoryId": category,
        "parameterValues": [new_param],
    }}


async def verify(client, business_id: str, sku: str):
    """Показать текущее состояние товара в Яндексе."""
    resp = await client.client.post(
        f"/v2/businesses/{business_id}/offer-mappings",
        json={"offerIds": [sku]},
        headers=client._get_headers(settings.yandex_accounts[0]),
    )
    resp.raise_for_status()
    mappings = resp.json().get("result", {}).get("offerMappings", [])
    if not mappings:
        logger.error(f"❌ {sku} не найден")
        return
    offer = mappings[0].get("offer", {})
    logger.info(f"📦 {sku}")
    logger.info(f"   marketCategoryId: {offer.get('marketCategoryId')}")
    logger.info(f"   name: {offer.get('name')}")
    logger.info(f"   description: {len(offer.get('description') or '')} симв.")
    logger.info(f"   pictures: {len(offer.get('pictures') or [])} шт.")
    for p in offer.get("parameterValues") or []:
        if p.get("parameterId") == PARAMETER_ID:
            logger.info(f"   инструкция: {p.get('value')}")


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--yes", action="store_true", help="без интерактивного подтверждения")
    ap.add_argument("--dry-run", action="store_true", help="только показать план")
    ap.add_argument("--limit", type=int, default=0, help="обновить только N товаров (тест)")
    ap.add_argument("--full", action="store_true", help="отправлять оффер целиком")
    ap.add_argument("--verify", metavar="SKU", help="показать состояние товара и выйти")
    args = ap.parse_args()

    client = get_yandex_client()
    business_id = settings.yandex_accounts[0].business_id

    if args.verify:
        await verify(client, business_id, args.verify)
        return

    logger.info(f"🔍 Читаю каталог Яндекса (business_id={business_id})...")
    offers = await collect_offers(client, business_id)      # 🔥 вот этого вызова не хватало
    if not offers:
        logger.warning("⚠️ Товары cndk-* не найдены.")
        return

    skus = sorted(offers)
    if args.limit:
        skus = skus[:args.limit]

    logger.info(f"📦 К обновлению: {len(skus)} товаров | режим: {'FULL' if args.full else 'PARTIAL'}")
    if args.dry_run:
        for s in skus[:10]:
            logger.info(f"   • {s} (cat={offers[s].get('marketCategoryId') or CATEGORY_FALLBACK})")
        logger.info("🅿️ dry-run: ничего не отправлено.")
        return

    if not args.yes:
        try:
            if input(f"Обновить {len(skus)} товаров? (yes/no): ").strip().lower() != "yes":
                logger.info("❌ Отменено.")
                return
        except EOFError:
            logger.error("❌ Нет TTY. Запусти с --yes или без флага -T.")
            return

    ok, failed, warned = 0, 0, 0
    total_batches = (len(skus) + BATCH_SIZE - 1) // BATCH_SIZE

    for i in range(0, len(skus), BATCH_SIZE):
        batch = skus[i:i + BATCH_SIZE]
        num = i // BATCH_SIZE + 1
        logger.info(f"🚀 Пачка {num}/{total_batches} ({len(batch)} шт.)...")

        mappings = [build_mapping(offers[oid], args.full) for oid in batch]
        try:
            result = await client.update_offer_mappings(business_id, mappings)
        except Exception as e:
            failed += len(batch)
            logger.error(f"   ❌ Исключение: {e}")
            await asyncio.sleep(1.5)
            continue

        # 🔥 разбираем per-offer warnings/errors, а не только status
        bad = set()
        for r in result.get("results", []) or []:
            oid = r.get("offerId")
            if r.get("errors"):
                bad.add(oid)
                logger.error(f"   ❌ {oid}: {r['errors']}")
            elif r.get("warnings"):
                warned += 1
                logger.warning(f"   ⚠️ {oid}: {[w.get('type') for w in r['warnings']]}")

        ok += len(batch) - len(bad)
        failed += len(bad)
        logger.info(f"   ✅ {len(batch) - len(bad)}/{len(batch)} применено")
        await asyncio.sleep(1.5)

    logger.info(f"🏁 Итого: применено {ok}, ошибок {failed}, с warnings {warned}, всего {len(skus)}")


if __name__ == "__main__":
    asyncio.run(main())
