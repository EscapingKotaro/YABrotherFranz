#!/usr/bin/env python3
"""
Скрипт для проверки каталога CNDK перед заливом в Яндекс.

Режимы:
  1. Поиск:    python3 find_games.py search "gta"
  2. Детали:   python3 find_games.py detail <id1> [id2,id3 ...]
  3. Статистика: python3 find_games.py stats

ID — это внутренний id слота (например 1241796), НЕ sellable_position_id.
Можно передавать пачку: detail 1240186,1240190,1253660
"""
import requests
import json
import sys

LOCAL_API_URL = "http://127.0.0.1:8090/api/sync/cndk-slots"
CHANNEL_ID = 15

BAD_INTENTS = [
    "filtered_out", "no_price", "variant_disabled", "variant_hidden",
    "product_disabled", "not_publishable", "delisted_confirmed"
]

# ============================================================================
# РЕЖИМ 1: ПОИСК С ПРОВЕРКОЙ "СУЕТЫ"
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
# РЕЖИМ 2: ДЕТАЛИ ПО ПАЧКЕ ID (один проход по каталогу)
# ============================================================================
def detail_mode(ids_str: str):
    # Парсим пачку ID: "1240186,1240190 1253660" → {"1240186", "1240190", "1253660"}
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
                target_ids.discard(slot_id)  # убираем из поиска, чтобы не искать повторно

        # Если нашли все — выходим досрочно
        if not target_ids:
            print(f"✅ Все {len(found)} найдены на странице {page}")
            break

        next_cursor = data.get("next_cursor")
        if not next_cursor:
            break
        if cursor == next_cursor:
            break
        cursor = next_cursor

    # === ВЫВОД ===
    if not found:
        print("😔 Ни один ID не найден в канале")
        return

    print(f"\n🎯 Найдено: {len(found)} из {len(found) + len(target_ids)} запрошенных")
    if target_ids:
        print(f"⚠️  Не найдены: {sorted(target_ids, key=int)}\n")

    # Выводим в порядке запроса (по возрастанию id)
    for slot_id in sorted(found.keys(), key=int):
        slot = found[slot_id]
        print(f"{'='*90}")
        print(f"📦 SLOT id={slot_id} | spid={slot.get('sellable_position_id')}")
        print(f"   🎮 {slot.get('product_name')} | {slot.get('product_variant_name')}")
        axis = slot.get("axis_values", {})
        print(f"   🎯 {axis.get('platform')} | {axis.get('tier')} | price_group={axis.get('price_group')}")
        target = slot.get("target", {})
        print(f"   💰 Цена: {target.get('amount')} {target.get('currency')}")
        print(f"{'='*90}")
        print(json.dumps(slot, indent=2, ensure_ascii=False))
        print()


# ============================================================================
# РЕЖИМ 3: СТАТИСТИКА ПО ВСЕМУ КАТАЛОГУ
# ============================================================================
def stats_mode():
    cursor = None
    page = 0
    total_scanned = 0
    publishable = 0
    with_description = 0
    without_description = 0

    by_platform = {}
    by_tier = {}

    print(f"📊 Считаем статистику по каналу {CHANNEL_ID}")
    print(f"📡 API: {LOCAL_API_URL}\n")
    print("⏳ Иду по каталогу...", flush=True)

    while True:
        page += 1
        params = {
            "channel_id": CHANNEL_ID,
            "limit": 100,
            "publishing_or_covered": True,
        }
        if cursor:
            params["cursor"] = cursor

        if page % 10 == 0:
            print(f"  страница {page}, просканировано: {total_scanned}, готовых: {publishable}", flush=True)

        try:
            resp = requests.get(LOCAL_API_URL, params=params, timeout=30)
            resp.raise_for_status()
            data = resp.json()
        except Exception as e:
            print(f"\n❌ Ошибка запроса: {e}")
            break

        if not data.get("success"):
            print(f"\n❌ API вернул ошибку: {data}")
            break

        slots = data.get("slots", [])
        total_scanned += len(slots)

        for slot in slots:
            publish = slot.get("publish", False)
            target = slot.get("target")
            intent = slot.get("intent_reason")

            if not publish:
                continue
            if not target:
                continue
            if intent in BAD_INTENTS:
                continue

            publishable += 1

            presentation = slot.get("presentation") or {}
            text = (presentation.get("text") or "").strip()

            if text:
                with_description += 1
            else:
                without_description += 1

            axis = slot.get("axis_values", {})
            platform = axis.get("platform", "unknown")
            by_platform[platform] = by_platform.get(platform, 0) + 1

            tier = axis.get("tier", "unknown")
            by_tier[tier] = by_tier.get(tier, 0) + 1

        next_cursor = data.get("next_cursor")
        if not next_cursor:
            break
        if cursor == next_cursor:
            break
        cursor = next_cursor

    print(f"\n{'='*70}")
    print(f"📊 ИТОГОВАЯ СТАТИСТИКА КАНАЛА {CHANNEL_ID}")
    print(f"{'='*70}\n")

    print(f"📦 Всего слотов в каталоге:           {total_scanned}")
    print(f"✅ Готовых к публикации:              {publishable}")
    print(f"   ├─ С описанием (text):             {with_description}")
    print(f"   └─ Без описания:                   {without_description}")

    if publishable > 0:
        pct = (with_description / publishable) * 100
        print(f"\n📝 Процент с описанием:               {pct:.1f}%")

    print(f"\n🎮 По платформам:")
    for p, count in sorted(by_platform.items(), key=lambda x: -x[1]):
        print(f"   {p:12s} → {count}")

    print(f"\n💎 По тирам:")
    for t, count in sorted(by_tier.items(), key=lambda x: -x[1]):
        print(f"   {t:12s} → {count}")

    print(f"\n{'='*70}")
    print(f"🏁 Просмотрено страниц: {page}, всего слотов: {total_scanned}")
    print(f"{'='*70}\n")


# ============================================================================
# MAIN
# ============================================================================
if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Использование:")
        print("  python3 find_games.py search <запрос>              # поиск (gta,ea sports fc)")
        print("  python3 find_games.py detail <id1> [id2,id3 ...]   # детали по id (пачка)")
        print("  python3 find_games.py stats                        # статистика по каталогу")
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
        # Собираем все аргументы после "detail" в одну строку
        ids_str = " ".join(sys.argv[2:])
        detail_mode(ids_str)
    elif mode == "stats":
        stats_mode()
    else:
        print(f"❌ Неизвестный режим: {mode}")
        sys.exit(1)