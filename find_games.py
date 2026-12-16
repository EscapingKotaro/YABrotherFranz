#!/usr/bin/env python3
"""
Скрипт для проверки каталога CNDK перед заливой в Яндекс.

Режимы:
  1. Поиск:     python3 find_games.py search "gta"
  2. Детали:    python3 find_games.py detail <id1> [id2,id3 ...]
  3. Статистика: python3 find_games.py stats
  4. SKU-чек:   python3 find_games.py sku   # проверка коллизий SKU
"""
import requests
import json
import sys
import re
from collections import Counter, defaultdict

LOCAL_API_URL = "http://127.0.0.1:8090/api/sync/cndk-slots"
CHANNEL_ID = 15

BAD_INTENTS = {
    "filtered_out", "no_price", "variant_disabled", "variant_hidden",
    "product_disabled", "not_publishable", "delisted_confirmed"
}


# ============================================================================
# УТИЛИТЫ
# ============================================================================

def fetch_all_slots(publishing_only=True):
    """Загружает все слоты из Амана с пагинацией."""
    slots = []
    cursor = None
    page = 0
    params_base = {"channel_id": CHANNEL_ID, "limit": 100}
    if publishing_only:
        params_base["publishing_or_covered"] = True

    while True:
        page += 1
        params = dict(params_base)
        if cursor:
            params["cursor"] = cursor

        try:
            resp = requests.get(LOCAL_API_URL, params=params, timeout=30)
            resp.raise_for_status()
            data = resp.json()
        except Exception as e:
            print(f"\n❌ Ошибка запроса (стр. {page}): {e}")
            break

        if not data.get("success"):
            print(f"\n❌ API ошибка: {data}")
            break

        page_slots = data.get("slots", [])
        slots.extend(page_slots)

        if page % 10 == 0:
            print(f"  стр. {page}: загружено {len(slots)} слотов...", flush=True)

        next_cursor = data.get("next_cursor")
        if not next_cursor or next_cursor == cursor:
            break
        cursor = next_cursor

    print(f"✅ Загружено {len(slots)} слотов за {page} страниц")
    return slots


def gen_sku(slot: dict) -> str:
    """Генерирует SKU по той же логике, что и catalog_sync._gen_external_id."""
    axis = slot.get("axis_values", {})
    platform = axis.get("platform", "").lower()
    tier = axis.get("tier", "").lower()
    price_group = axis.get("price_group", "")
    consoles = slot.get("product_variant_consoles", [])

    if platform == "psn":
        platform_code = "ps4" if price_group == "ps4_only" else "ps5"
    elif platform == "nintendo":
        platform_code = "sw2" if ("switch_2" in consoles and "switch" not in consoles) else "sw"
    elif platform == "xbox":
        platform_code = "xn1" if ("xbox_one" in consoles and "xbox_series" not in consoles) else "xns"
    elif platform == "steam":
        platform_code = "pc"
    else:
        platform_code = platform

    method = ""
    if platform == "psn":
        method = "-p3" if tier == "premium" else "-p2"
    elif platform in ("nintendo", "xbox"):
        method = "-prem" if tier == "premium" else "-norm"

    game_name = slot.get("product_name") or slot.get("product_variant_name") or "Unknown_Game"
    game_slug = re.sub(r'[^A-Za-z0-9\s]', '', game_name)
    game_slug = re.sub(r'\s+', '_', game_slug.strip())

    variant = slot.get("product_variant_name", "")
    base = slot.get("product_name", "")
    edition = ""
    if variant and base and variant.lower().startswith(base.lower()):
        edition = variant[len(base):].strip(" :-_|")
    else:
        edition = variant

    edition_slug = ""
    if edition:
        edition_slug = re.sub(r'[^A-Za-z0-9\s]', '', edition)
        edition_slug = re.sub(r'\s+', '_', edition_slug.strip())

    if edition_slug and edition_slug.lower() != game_slug.lower():
        return f"cndk-{platform_code}{method}-{game_slug}-{edition_slug}"
    else:
        return f"cndk-{platform_code}{method}-{game_slug}"


# ============================================================================
# РЕЖИМ 1: ПОИСК
# ============================================================================
def search_mode(query: str):
    cursor = None
    page = 0
    found_games = []
    total_scanned = 0
    search_terms = [q.lower() for q in query.split(",")]

    print(f"🔍 Ищу: {search_terms}")
    print(f"📡 Канал: {CHANNEL_ID}\n")

    while True:
        page += 1
        params = {"channel_id": CHANNEL_ID, "limit": 100, "publishing_or_covered": True}
        if cursor:
            params["cursor"] = cursor

        print(f"[Стр. {page}] ...", end=" ", flush=True)

        try:
            resp = requests.get(LOCAL_API_URL, params=params, timeout=30)
            resp.raise_for_status()
            data = resp.json()
        except Exception as e:
            print(f"\n❌ Ошибка: {e}")
            break

        if not data.get("success"):
            print(f"\n❌ API ошибка: {data}")
            break

        slots = data.get("slots", [])
        total_scanned += len(slots)

        for slot in slots:
            name = slot.get("product_name", "").lower()
            variant = slot.get("product_variant_name", "").lower()

            if not any(t in name or t in variant for t in search_terms):
                continue

            publish = slot.get("publish", False)
            target = slot.get("target")
            intent = slot.get("intent_reason")

            presentation = slot.get("presentation") or {}
            title = presentation.get("title", "")
            text = presentation.get("text", "")
            gallery = presentation.get("gallery", [])

            img_count = len(gallery)
            has_cover = any("cover" in (img.get("type", "") or "").lower() for img in gallery)
            has_screenshot = any("screenshot" in (img.get("type", "") or "").lower() for img in gallery)

            review_status = slot.get("product_variant_review_status", "unknown")
            consoles = slot.get("product_variant_consoles", [])
            axis = slot.get("axis_values", {})

            issues = []
            if not publish:
                issues.append("❌ publish=False")
            if not target:
                issues.append("❌ нет цены")
            if intent in BAD_INTENTS:
                issues.append(f"❌ intent={intent}")
            if not title:
                issues.append("⚠️ нет title")
            if not text:
                issues.append("⚠️ нет описания")
            if img_count == 0:
                issues.append("🔥 НЕТ КАРТИНОК")
            elif img_count < 3:
                issues.append(f"⚠️ мало картинок ({img_count})")
            if review_status != "confirmed":
                issues.append(f"⚠️ review={review_status}")

            found_games.append({
                "id": slot.get("id"),
                "spid": slot.get("sellable_position_id"),
                "name": slot.get("product_name"),
                "variant": slot.get("product_variant_name"),
                "platform": axis.get("platform"),
                "tier": axis.get("tier"),
                "delivery": axis.get("delivery_type"),
                "price": f"{target['amount']} {target['currency']}" if target else None,
                "publish": publish,
                "intent": intent,
                "title": title[:50] + "..." if len(title) > 50 else title,
                "text_len": len(text),
                "img_count": img_count,
                "has_cover": has_cover,
                "has_screenshot": has_screenshot,
                "review": review_status,
                "consoles": consoles,
                "issues": issues,
            })

        print(f"скан: {len(slots)}, найдено: {len(found_games)}")

        next_cursor = data.get("next_cursor")
        if not next_cursor:
            print(f"\n✅ Конец каталога. Просмотрено: {total_scanned}")
            break
        cursor = next_cursor

    print(f"\n{'='*90}")
    print(f"🎯 НАЙДЕНО: {len(found_games)}")
    print(f"{'='*90}\n")

    if not found_games:
        print("😔 Ничего не найдено. Попробуй другой запрос.")
        return

    def sort_key(g):
        critical = sum(1 for i in g["issues"] if i.startswith("❌") or "НЕТ КАРТИНОК" in i)
        return (critical, -g["img_count"])

    found_games.sort(key=sort_key)

    for g in found_games:
        critical_issues = [i for i in g["issues"] if i.startswith("❌") or "НЕТ КАРТИНОК" in i]
        if not critical_issues:
            status = "✅ ГОТОВ К ЗАЛИВУ"
        elif len(critical_issues) <= 2:
            status = "⚠️  Частично готов"
        else:
            status = "❌ Не готов"

        print(f"{status}")
        print(f"  📦 id={g['id']}  |  spid={g['spid']}")
        print(f"  🎮 {g['name']}")
        print(f"  📝 Вариант: {g['variant']}")
        print(f"  🎯 {g['platform']} | {g['tier']} | {g['delivery']}")
        print(f"  💰 Цена: {g['price'] or 'НЕТ'}")
        print(f"  🖼  Картинки: {g['img_count']} (cover={g['has_cover']}, screens={g['has_screenshot']})")
        print(f"  📄 Title: '{g['title']}'")
        print(f"  📄 Описание: {g['text_len']} симв.")
        print(f"  🔍 Review: {g['review']} | Consoles: {g['consoles']}")
        if g["issues"]:
            print(f"  ⚡ Проблемы: {', '.join(g['issues'])}")
        print("-" * 90)

    ready = sum(1 for g in found_games if not any(i.startswith("❌") or "НЕТ КАРТИНОК" in i for i in g["issues"]))
    print(f"\n📊 Итого: {ready} из {len(found_games)} готовы к заливке")
    print(f"💡 Для залива нужен: publish=True + цена + title + >=1 картинка")


# ============================================================================
# РЕЖИМ 2: ДЕТАЛИ ПО ПАЧКЕ ID
# ============================================================================
def detail_mode(ids_str: str):
    target_ids = set()
    for part in ids_str.replace(",", " ").split():
        part = part.strip()
        if part:
            target_ids.add(part)

    print(f"🔍 Ищу детали по id: {sorted(target_ids, key=int)}")
    print(f"📡 Канал: {CHANNEL_ID}\n")

    found = {}
    cursor = None
    page = 0

    while True:
        page += 1
        params = {"channel_id": CHANNEL_ID, "limit": 100}
        if cursor:
            params["cursor"] = cursor

        try:
            resp = requests.get(LOCAL_API_URL, params=params, timeout=30)
            resp.raise_for_status()
            data = resp.json()
        except Exception as e:
            print(f"❌ Ошибка запроса: {e}")
            return

        if not data.get("success"):
            print(f"❌ API ошибка: {data}")
            return

        slots = data.get("slots", [])
        for slot in slots:
            slot_id = str(slot.get("id"))
            if slot_id in target_ids:
                found[slot_id] = slot
                target_ids.discard(slot_id)

        if not target_ids:
            print(f"✅ Все {len(found)} найдены на странице {page}")
            break

        next_cursor = data.get("next_cursor")
        if not next_cursor:
            break
        if cursor == next_cursor:
            break
        cursor = next_cursor

    if not found:
        print("😔 Ни один ID не найден в канале")
        return

    print(f"\n🎯 Найдено: {len(found)} из {len(found) + len(target_ids)} запрошенных")
    if target_ids:
        print(f"⚠️  Не найдены: {sorted(target_ids, key=int)}\n")

    for slot_id in sorted(found.keys(), key=int):
        slot = found[slot_id]
        print(f"{'='*90}")
        print(f"📦 SLOT id={slot_id} | spid={slot.get('sellable_position_id')}")
        print(f"   🎮 {slot.get('product_name')} | {slot.get('product_variant_name')}")
        axis = slot.get("axis_values", {})
        print(f"   🎯 {axis.get('platform')} | {axis.get('tier')} | price_group={axis.get('price_group')}")
        target = slot.get("target", {})
        print(f"   💰 Цена: {target.get('amount')} {target.get('currency')}")
        print(f"   🔑 SKU: {gen_sku(slot)}")
        print(f"{'='*90}")
        print(json.dumps(slot, indent=2, ensure_ascii=False))
        print()


# ============================================================================
# РЕЖИМ 3: РАСШИРЕННАЯ СТАТИСТИКА ПО АМАНУ
# ============================================================================
def stats_mode():
    print(f"📊 Собираю полную статистику по каналу {CHANNEL_ID}")
    print(f"📡 API: {LOCAL_API_URL}\n")
    print("⏳ Загружаю каталог...", flush=True)

    all_slots = fetch_all_slots(publishing_only=False)

    # === БАЗОВЫЕ СЧЁТЧИКИ ===
    total = len(all_slots)
    publish_true = sum(1 for s in all_slots if s.get("publish"))
    publish_false = total - publish_true

    ready = 0
    no_price = 0
    bad_intent = 0
    no_title = 0
    no_text = 0
    no_images = 0
    not_confirmed = 0

    # === РАСПРЕДЕЛЕНИЯ ===
    by_platform = Counter()
    by_tier = Counter()
    by_price_group = Counter()
    by_delivery = Counter()
    by_review = Counter()
    by_console_set = Counter()

    img_distribution = Counter()  # 0, 1-2, 3-5, 6-10, 11+
    text_len_buckets = Counter()  # 0, 1-500, 501-1500, 1501-3000, 3000+
    price_buckets = Counter()     # <500, 500-1000, 1001-2000, 2001-3500, 3500+

    # === УНИКАЛЬНЫЕ ИГРЫ ===
    unique_games = set()
    unique_variants = set()
    product_to_slots = defaultdict(list)  # product_name -> [slots]

    for slot in all_slots:
        publish = slot.get("publish", False)
        target = slot.get("target")
        intent = slot.get("intent_reason")
        presentation = slot.get("presentation") or {}
        axis = slot.get("axis_values", {})
        consoles = slot.get("product_variant_consoles", [])

        platform = axis.get("platform", "unknown")
        tier = axis.get("tier", "unknown")
        price_group = axis.get("price_group", "unknown")
        delivery = axis.get("delivery_type", "unknown")
        review = slot.get("product_variant_review_status", "unknown")

        by_platform[platform] += 1
        by_tier[tier] += 1
        by_price_group[price_group] += 1
        by_delivery[delivery] += 1
        by_review[review] += 1

        # Набор консолей как ключ
        console_key = tuple(sorted(consoles)) if consoles else ("none",)
        by_console_set[console_key] += 1

        # Картинки
        gallery = presentation.get("gallery", [])
        img_count = len(gallery)
        if img_count == 0:
            img_distribution["0"] += 1
        elif img_count <= 2:
            img_distribution["1-2"] += 1
        elif img_count <= 5:
            img_distribution["3-5"] += 1
        elif img_count <= 10:
            img_distribution["6-10"] += 1
        else:
            img_distribution["11+"] += 1

        # Текст
        text = (presentation.get("text") or "").strip()
        text_len = len(text)
        if text_len == 0:
            text_len_buckets["0"] += 1
        elif text_len <= 500:
            text_len_buckets["1-500"] += 1
        elif text_len <= 1500:
            text_len_buckets["501-1500"] += 1
        elif text_len <= 3000:
            text_len_buckets["1501-3000"] += 1
        else:
            text_len_buckets["3000+"] += 1

        # Цена
        if target:
            try:
                price = float(target.get("amount", 0))
                if price < 500:
                    price_buckets["<500"] += 1
                elif price <= 1000:
                    price_buckets["500-1000"] += 1
                elif price <= 2000:
                    price_buckets["1001-2000"] += 1
                elif price <= 3500:
                    price_buckets["2001-3500"] += 1
                else:
                    price_buckets["3500+"] += 1
            except (ValueError, TypeError):
                price_buckets["invalid"] += 1
        else:
            price_buckets["no_price"] += 1

        # Уникальные игры
        pname = slot.get("product_name", "")
        pvariant = slot.get("product_variant_name", "")
        if pname:
            unique_games.add(pname)
            product_to_slots[pname].append(slot)
        if pvariant:
            unique_variants.add(pvariant)

        # Готовность
        if not publish:
            continue
        if not target:
            no_price += 1
            continue
        if intent in BAD_INTENTS:
            bad_intent += 1
            continue
        if not presentation.get("title"):
            no_title += 1
            continue
        if not text:
            no_text += 1
            continue
        if img_count == 0:
            no_images += 1
            continue
        if review != "confirmed":
            not_confirmed += 1
            continue
        ready += 1

    # === ВЫВОД ===
    print(f"\n{'='*70}")
    print(f"📊 ПОЛНАЯ СТАТИСТИКА КАНАЛА {CHANNEL_ID}")
    print(f"{'='*70}\n")

    print(f"📦 ВСЕГО СЛОТОВ:              {total}")
    print(f"   ├─ publish=True:           {publish_true}")
    print(f"   └─ publish=False:          {publish_false}")

    print(f"\n✅ ГОТОВЫХ К ЗАЛИВУ:          {ready}  ({ready*100//total if total else 0}%)")
    print(f"   ❌ Нет цены:               {no_price}")
    print(f"   ❌ Bad intent:             {bad_intent}")
    print(f"   ⚠️  Нет title:             {no_title}")
    print(f"   ⚠️  Нет описания:          {no_text}")
    print(f"   ⚠️  Нет картинок:          {no_images}")
    print(f"   ⚠️  Review != confirmed:   {not_confirmed}")

    print(f"\n🎮 УНИКАЛЬНЫЕ ИГРЫ:           {len(unique_games)}")
    print(f"🎮 УНИКАЛЬНЫЕ ВАРИАНТЫ:       {len(unique_variants)}")
    print(f"📊 СРЕДНЕЕ ВАРИАНТОВ/ИГРУ:    {len(unique_variants)/len(unique_games):.1f}" if unique_games else "")

    print(f"\n{'─'*70}")
    print("🎯 ПО ПЛАТФОРМАМ:")
    for p, count in by_platform.most_common():
        pct = count * 100 // total
        print(f"   {p:12s} → {count:5d}  ({pct}%)")

    print(f"\n💎 ПО ТИРАМ:")
    for t, count in by_tier.most_common():
        print(f"   {t:12s} → {count:5d}")

    print(f"\n💰 ПО PRICE_GROUP:")
    for pg, count in by_price_group.most_common():
        print(f"   {pg:12s} → {count:5d}")

    print(f"\n🚚 ПО ДОСТАВКЕ:")
    for d, count in by_delivery.most_common():
        print(f"   {d:12s} → {count:5d}")

    print(f"\n🔍 ПО REVIEW STATUS:")
    for r, count in by_review.most_common():
        flag = "✅" if r == "confirmed" else "⚠️"
        print(f"   {flag} {r:15s} → {count:5d}")

    print(f"\n🖼  РАСПРЕДЕЛЕНИЕ КАРТИНОК:")
    for bucket in ["0", "1-2", "3-5", "6-10", "11+"]:
        count = img_distribution.get(bucket, 0)
        bar = "█" * (count // 20) if count else ""
        print(f"   {bucket:6s} → {count:5d}  {bar}")

    print(f"\n📝 ДЛИНА ОПИСАНИЯ:")
    for bucket in ["0", "1-500", "501-1500", "1501-3000", "3000+"]:
        count = text_len_buckets.get(bucket, 0)
        bar = "█" * (count // 20) if count else ""
        print(f"   {bucket:10s} → {count:5d}  {bar}")

    print(f"\n💵 РАСПРЕДЕЛЕНИЕ ЦЕН:")
    for bucket in ["no_price", "<500", "500-1000", "1001-2000", "2001-3500", "3500+", "invalid"]:
        count = price_buckets.get(bucket, 0)
        if count:
            print(f"   {bucket:10s} → {count:5d}")

    print(f"\n🎮 ТОП-10 НАБОРОВ КОНСОЛЕЙ:")
    for consoles, count in by_console_set.most_common(10):
        print(f"   {', '.join(consoles):40s} → {count}")

    # Игры с наибольшим числом вариантов
    print(f"\n🏆 ТОП-10 ИГР ПО КОЛИЧЕСТВУ ВАРИАНТОВ:")
    top_games = sorted(product_to_slots.items(), key=lambda x: -len(x[1]))[:10]
    for game, slots in top_games:
        platforms = set()
        for s in slots:
            ax = s.get("axis_values", {})
            pg = ax.get("price_group", "")
            p = ax.get("platform", "")
            if p == "psn" and pg == "ps4_only":
                platforms.add("PS4-only")
            elif p == "psn":
                platforms.add("PS5/PS4")
            else:
                platforms.add(p)
        print(f"   {game:40s} → {len(slots):3d} вариантов  ({', '.join(sorted(platforms))})")

    print(f"\n{'='*70}")
    print(f"🏁 Готово!")
    print(f"{'='*70}\n")


# ============================================================================
# РЕЖИМ 4: ПРОВЕРКА SKU НА КОЛЛИЗИИ
# ============================================================================
def sku_check_mode():
    print(f"🔍 Проверяю SKU на коллизии (канал {CHANNEL_ID})")
    print(f"📡 API: {LOCAL_API_URL}\n")
    print("⏳ Загружаю каталог...", flush=True)

    all_slots = fetch_all_slots(publishing_only=True)

    # Фильтруем только готовые
    ready_slots = []
    for slot in all_slots:
        if not slot.get("publish", False):
            continue
        if slot.get("intent_reason") in BAD_INTENTS:
            continue
        if not slot.get("target"):
            continue
        ready_slots.append(slot)

    print(f"📦 Готовых слотов: {len(ready_slots)} из {len(all_slots)}")
    print(f"\n⏳ Генерирую SKU...", flush=True)

    sku_to_slots = defaultdict(list)
    for slot in ready_slots:
        sku = gen_sku(slot)
        sku_to_slots[sku].append(slot)

    # Статистика
    total_skus = len(sku_to_slots)
    unique_skus = sum(1 for slots in sku_to_slots.values() if len(slots) == 1)
    colliding_skus = sum(1 for slots in sku_to_slots.values() if len(slots) > 1)
    max_collision = max((len(slots) for slots in sku_to_slots.values()), default=0)

    print(f"\n{'='*70}")
    print(f"📊 РЕЗУЛЬТАТЫ ПРОВЕРКИ SKU")
    print(f"{'='*70}\n")

    print(f"📦 Всего готовых слотов:      {len(ready_slots)}")
    print(f"🔑 Уникальных SKU:            {total_skus}")
    print(f"✅ Без коллизий:              {unique_skus}")
    print(f"❌ С коллизиями:              {colliding_skus}")
    print(f"🔥 Макс. коллизий на SKU:     {max_collision}")

    if colliding_skus == 0:
        print(f"\n🎉 ИДЕАЛЬНО! Коллизий нет — все SKU уникальны.")
        print(f"   Ожидаемое кол-во карточек на Яндексе: {total_skus}")
    else:
        print(f"\n⚠️  НАЙДЕНЫ КОЛЛИЗИИ! Нужно исправить _gen_external_id.")
        print(f"   Реальное кол-во карточек на Яндексе: {total_skus} (потеряно {len(ready_slots) - total_skus})")

        # Показать коллизии
        print(f"\n{'─'*70}")
        print("❌ СПИСОК КОЛЛИЗИЙ:")
        print(f"{'─'*70}\n")

        for sku, slots in sorted(sku_to_slots.items(), key=lambda x: -len(x[1])):
            if len(slots) <= 1:
                continue
            print(f"🔑 SKU: {sku}")
            print(f"   Коллизий: {len(slots)} слотов → 1 карточка")
            for s in slots:
                axis = s.get("axis_values", {})
                target = s.get("target", {})
                print(f"   • id={s.get('id')} | spid={s.get('sellable_position_id')}")
                print(f"     {s.get('product_name')} | {s.get('product_variant_name')}")
                print(f"     {axis.get('platform')} | {axis.get('tier')} | price_group={axis.get('price_group')}")
                print(f"     Цена: {target.get('amount')} {target.get('currency')}")
            print()

    # Распределение по платформам
    print(f"\n{'─'*70}")
    print("🎯 РАСПРЕДЕЛЕНИЕ SKU ПО ПЛАТФОРМАМ:")
    print(f"{'─'*70}\n")

    platform_skus = Counter()
    for sku in sku_to_slots:
        parts = sku.split("-")
        if len(parts) >= 2:
            platform_skus[parts[1]] += 1

    for p, count in platform_skus.most_common():
        print(f"   {p:10s} → {count:5d} SKU")

    print(f"\n{'='*70}")
    print(f"🏁 Готово!")
    print(f"{'='*70}\n")


# ============================================================================
# MAIN
# ============================================================================
if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Использование:")
        print("  python3 find_games.py search <запрос>              # поиск (gta,ea sports fc)")
        print("  python3 find_games.py detail <id1> [id2,id3 ...]   # детали по id (пачка)")
        print("  python3 find_games.py stats                        # расширенная статистика")
        print("  python3 find_games.py sku                          # проверка SKU на коллизии")
        sys.exit(1)

    mode = sys.argv[1].lower()

    if mode == "search":
        if len(sys.argv) < 3:
            print("❌ Укажи запрос: python3 find_games.py search gta")
            sys.exit(1)
        search_mode(sys.argv[2])
    elif mode == "detail":
        if len(sys.argv) < 3:
            print("❌ Укажи ID: python3 find_games.py detail 1240186,1240190,1253660")
            sys.exit(1)
        ids_str = " ".join(sys.argv[2:])
        detail_mode(ids_str)
    elif mode == "stats":
        stats_mode()
    elif mode == "sku":
        sku_check_mode()
    else:
        print(f"❌ Неизвестный режим: {mode}")
        sys.exit(1)