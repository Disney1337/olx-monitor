"""
Моніторинг свіжих оголошень iPhone на OLX.ua через Playwright (headless Chromium).

Чому не requests: OLX захищає /api/v1/offers бот-детектом (Akamai/DataDome-подібний),
який вимагає проходження JS-челенджа в реальному браузерному рушії — статичні
HTTP-запити (навіть з прогрітою сесією й повним набором заголовків) ловлять 403.

Підхід:
  1. Headless Chromium реально відкриває сторінку пошуку OLX.
  2. Браузер сам, зсередини, робить XHR-запит до /api/v1/offers (той самий, що й
     звичайний користувач) — з усіма куками/фінгерпринтами, які генерує сам рушій.
  3. Ми перехоплюємо цю мережеву відповідь і дістаємо з неї чистий JSON.
  4. Якщо з якоїсь причини перехопити API-відповідь не вдалось — фолбек:
     витягуємо картки оголошень прямо з DOM сторінки.

Встановлення (один раз):
    pip install playwright
    playwright install chromium

Запуск:
    python olx_iphone_monitor.py --once
    python olx_iphone_monitor.py --interval 60
    python olx_iphone_monitor.py --query "iphone 15" --price-from 10000 --price-to 25000
"""

import argparse
import html as html_escape
import json
import os
import sys
import time
import webbrowser
from pathlib import Path
from typing import Any

import requests
from playwright.sync_api import sync_playwright, TimeoutError as PWTimeoutError

API_PATH_MARKER = "/api/v1/offers"
# окрема категорія "Мобільні телефони та смартфони" — НЕ "Аксесуари для телефонів",
# де лежать чохли/скло/плати. Це відсікає більшість сміття ще до фільтра по назві.
SEARCH_PAGE_URL = "https://www.olx.ua/uk/elektronika/telefony-i-aksesuary/mobilnye-telefony-smartfony/q-{query}/"
SEEN_FILE = Path(__file__).parent / "seen_ids.json"
REPORT_FILE = Path(__file__).parent / "new_offers.html"

# слова-маркери аксесуарів/запчастин, яких не має бути в назві живого телефону
JUNK_KEYWORDS = [
    "чохол", "чехол", "скло", "стекло", "захисне", "защитное",
    "плата", "дисплей", "екран", "экран", "акб", "батаре", "батар",
    "шлейф", "корпус", "камера на", "запчаст", "деталь", "деталі",
    "зарядк", "кабель", "адаптер", "тримач", "держатель", "ремінец",
    "ремешок", "сумка", "пленка", "плівка", "стилус", "підставка",
    "powerbank", "повербанк", "навушник", "наушник",
]


def is_real_phone_listing(title: str) -> bool:
    lowered = title.lower()
    return not any(junk in lowered for junk in JUNK_KEYWORDS)

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def load_seen_ids() -> dict[str, float]:
    """Повертає {id: остання відома ціна}. Підтримує старий формат (просто
    список ID без цін) — такі записи отримують ціну None (без історії)."""
    if SEEN_FILE.exists():
        try:
            raw = json.loads(SEEN_FILE.read_text(encoding="utf-8"))
            if isinstance(raw, list):
                return {str(i): None for i in raw}
            if isinstance(raw, dict):
                return {str(k): v for k, v in raw.items()}
        except (json.JSONDecodeError, OSError):
            pass
    return {}


def save_seen_ids(seen: dict[str, float]) -> None:
    SEEN_FILE.write_text(json.dumps(seen, ensure_ascii=False), encoding="utf-8")


def parse_price_number(offer: dict[str, Any]) -> float | None:
    """Дістає ціну як число (грн) для порівняння — з API або з текстового лейбла DOM-фолбека."""
    for param in offer.get("params", []):
        if param.get("key") == "price":
            value = param.get("value", {})
            num = value.get("value")
            if num is not None:
                try:
                    return float(num)
                except (TypeError, ValueError):
                    pass
    label = offer.get("_price_label", "")
    digits = "".join(ch for ch in label if ch.isdigit())
    return float(digits) if digits else None


def build_search_url(query: str, price_from: int | None, price_to: int | None) -> str:
    url = SEARCH_PAGE_URL.format(query=query.replace(" ", "-"))
    extra = []
    if price_from:
        extra.append(f"search%5Bfilter_float_price%3Afrom%5D={price_from}")
    if price_to:
        extra.append(f"search%5Bfilter_float_price%3Ato%5D={price_to}")
    extra.append("search%5Border%5D=created_at:desc")
    if extra:
        url += "?" + "&".join(extra)
    return url


def fetch_offers_via_browser(query: str, price_from: int | None = None,
                              price_to: int | None = None, timeout_ms: int = 20000) -> list[dict[str, Any]]:
    url = build_search_url(query, price_from, price_to)
    captured: dict[str, Any] = {}

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            user_agent=UA,
            locale="uk-UA",
            viewport={"width": 1366, "height": 900},
        )
        page = context.new_page()

        def on_response(response):
            if API_PATH_MARKER in response.url and response.status == 200:
                try:
                    data = response.json()
                    if "data" in data:
                        captured["offers"] = data["data"]
                except Exception:
                    pass

        page.on("response", on_response)

        try:
            page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
            # даємо час фоновому XHR до /api/v1/offers відпрацювати
            page.wait_for_timeout(4000)
            if "offers" not in captured:
                # останній шанс: чекаємо прямо на мережеву подію
                try:
                    with page.expect_response(
                        lambda r: API_PATH_MARKER in r.url, timeout=8000
                    ) as resp_info:
                        page.reload(wait_until="domcontentloaded")
                    resp = resp_info.value
                    data = resp.json()
                    captured["offers"] = data.get("data", [])
                except PWTimeoutError:
                    pass
        finally:
            if "offers" not in captured:
                captured["offers"] = extract_offers_from_dom(page)
            browser.close()

    return captured.get("offers", [])


def extract_offers_from_dom(page) -> list[dict[str, Any]]:
    """Фолбек: якщо API-відповідь перехопити не вдалось, дістаємо дані прямо
    з карток оголошень у DOM (селектор data-testid="l-card" — поточна розмітка OLX)."""
    try:
        cards = page.query_selector_all('[data-testid="l-card"]')
    except Exception:
        return []

    offers = []
    for card in cards:
        try:
            link_el = card.query_selector("a")
            href = link_el.get_attribute("href") if link_el else None
            if href and href.startswith("/"):
                href = "https://www.olx.ua" + href

            title_el = card.query_selector('h4, h6, [data-cy="ad-card-title"]')
            title = title_el.inner_text().strip() if title_el else "без назви"

            price_el = card.query_selector('[data-testid="ad-price"]')
            price_label = price_el.inner_text().strip() if price_el else "ціна не вказана"

            location_el = card.query_selector('[data-testid="location-date"]')
            location_text = location_el.inner_text().strip() if location_el else ""

            img_el = card.query_selector("img")
            photo_url = img_el.get_attribute("src") if img_el else None

            ad_id = None
            if href:
                import re
                m = re.search(r"-ID([A-Za-z0-9]+)\.html", href)
                if m:
                    ad_id = m.group(1)

            offers.append({
                "id": ad_id or href,
                "title": title,
                "url": href,
                "_price_label": price_label,
                "_location_text": location_text,
                "_photo_url": photo_url,
            })
        except Exception:
            continue
    return offers


def format_offer(offer: dict[str, Any]) -> str:
    title = offer.get("title", "без назви")
    oid = offer.get("id")
    url = offer.get("url", "")

    if "_price_label" in offer:
        price = offer["_price_label"]
        city = offer.get("_location_text", "місто невідоме")
        created = ""
    else:
        price = "ціна не вказана"
        for param in offer.get("params", []):
            if param.get("key") == "price":
                value = param.get("value", {})
                price = value.get("label") or f"{value.get('value')} {value.get('currency', '')}"
                break
        city = offer.get("location", {}).get("city", {}).get("name", "місто невідоме")
        created = offer.get("created_time") or offer.get("last_refresh_time") or ""

    return f"[{oid}] {title}\n  💰 {price} | 📍 {city} | 🕒 {created}\n  🔗 {url}"


def offer_price_and_city(offer: dict[str, Any]) -> tuple[str, str]:
    if "_price_label" in offer:
        return offer["_price_label"], offer.get("_location_text", "місто невідоме")

    price = "ціна не вказана"
    for param in offer.get("params", []):
        if param.get("key") == "price":
            value = param.get("value", {})
            price = value.get("label") or f"{value.get('value')} {value.get('currency', '')}"
            break
    city = offer.get("location", {}).get("city", {}).get("name", "місто невідоме")
    return price, city


def write_and_open_report(new_offers: list[dict[str, Any]]) -> None:
    """Генерує HTML-сторінку зі справжніми клікабельними посиланнями на нові
    оголошення і одразу відкриває її в дефолтному браузері — бо в консолі
    (IDLE/cmd) надрукований текст посилання не клікабельний."""
    rows = []
    for offer in reversed(new_offers):
        title = html_escape.escape(offer.get("title", "без назви"))
        url = html_escape.escape(offer.get("url", "#"))
        price, city = offer_price_and_city(offer)
        price = html_escape.escape(str(price))
        city = html_escape.escape(str(city))
        photo_url = extract_photo_url(offer)
        photo_html = (
            f'<img src="{html_escape.escape(photo_url)}" alt="" class="thumb">'
            if photo_url else '<div class="thumb thumb-placeholder">📱</div>'
        )
        rows.append(f"""
        <li class="offer">
          {photo_html}
          <div class="offer-body">
            <a href="{url}" target="_blank" rel="noopener noreferrer">{title}</a>
            <div class="meta">💰 <b>{price}</b> &nbsp;|&nbsp; 📍 {city}</div>
          </div>
        </li>""")

    page = f"""<!DOCTYPE html>
<html lang="uk">
<head>
<meta charset="utf-8">
<title>Нові оголошення iPhone — OLX</title>
<style>
  * {{ box-sizing:border-box; }}
  body {{ font-family: -apple-system, Segoe UI, Arial, sans-serif; background:#f4f4f5; margin:0; padding:24px; }}
  h1 {{ font-size:20px; color:#1a1a1a; margin-bottom:4px; }}
  ul {{ list-style:none; padding:0; margin:16px 0 0; display:flex; flex-direction:column; gap:10px; }}
  .offer {{ background:#fff; border-radius:14px; padding:12px; display:flex; gap:14px;
            align-items:flex-start; box-shadow:0 1px 4px rgba(0,0,0,.08); transition:transform .1s; }}
  .offer:hover {{ transform:translateY(-1px); box-shadow:0 3px 10px rgba(0,0,0,.12); }}
  .thumb {{ width:88px; height:88px; border-radius:10px; object-fit:cover; flex-shrink:0; background:#eee; }}
  .thumb-placeholder {{ display:flex; align-items:center; justify-content:center; font-size:32px; }}
  .offer-body {{ display:flex; flex-direction:column; justify-content:center; min-width:0; }}
  .offer a {{ font-size:15px; font-weight:600; color:#111; text-decoration:none; line-height:1.3; }}
  .offer a:hover {{ color:#0a66c2; text-decoration:underline; }}
  .meta {{ margin-top:6px; font-size:13px; color:#555; }}
  .meta b {{ color:#1a7f37; }}
  .stamp {{ color:#999; font-size:12px; margin-top:20px; }}
</style>
</head>
<body>
  <h1>Нові оголошення iPhone на OLX ({len(new_offers)})</h1>
  <ul>{''.join(rows)}</ul>
  <div class="stamp">Оновлено: {time.strftime('%Y-%m-%d %H:%M:%S')}</div>
</body>
</html>"""

    REPORT_FILE.write_text(page, encoding="utf-8")
    webbrowser.open(REPORT_FILE.resolve().as_uri())


def extract_photo_url(offer: dict[str, Any]) -> str | None:
    """Дістає пряме посилання на фото оголошення. OLX API віддає шаблон з
    плейсхолдерами розміру (;s={width}x{height}) — підставляємо конкретний розмір."""
    photos = offer.get("photos") or []
    if photos:
        link = photos[0].get("link")
        if link:
            return link.replace("{width}", "800").replace("{height}", "600")
    # DOM-фолбек кладе фото прямо в offer["_photo_url"]
    return offer.get("_photo_url")


def build_inline_keyboard(url: str) -> dict[str, Any]:
    return {"inline_keyboard": [[{"text": "📱 Переглянути на OLX", "url": url}]]}


def send_telegram_message(token: str, chat_id: str, text: str, url: str | None = None) -> None:
    api_url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload: dict[str, Any] = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": False,
    }
    if url:
        payload["reply_markup"] = json.dumps(build_inline_keyboard(url))
    try:
        resp = requests.post(api_url, json=payload, timeout=10)
        if resp.status_code != 200:
            print(f"[!] Telegram API відповів {resp.status_code}: {resp.text}", file=sys.stderr)
    except requests.RequestException as e:
        print(f"[!] Не вдалось надіслати в Telegram: {e}", file=sys.stderr)


def send_telegram_photo(token: str, chat_id: str, photo_url: str, caption: str, url: str) -> bool:
    """Шле фото оголошення з підписом і кнопкою. Повертає False, якщо не вдалось
    (наприклад фото недоступне), щоб викликач зробив фолбек на звичайний текст."""
    api_url = f"https://api.telegram.org/bot{token}/sendPhoto"
    payload = {
        "chat_id": chat_id,
        "photo": photo_url,
        "caption": caption,
        "parse_mode": "HTML",
        "reply_markup": json.dumps(build_inline_keyboard(url)),
    }
    try:
        resp = requests.post(api_url, json=payload, timeout=15)
        if resp.status_code != 200:
            print(f"[!] Telegram sendPhoto відповів {resp.status_code}: {resp.text}", file=sys.stderr)
            return False
        return True
    except requests.RequestException as e:
        print(f"[!] Не вдалось надіслати фото в Telegram: {e}", file=sys.stderr)
        return False


def notify_telegram(new_offers: list[dict[str, Any]], token: str, chat_id: str,
                     best_id: str | None = None) -> None:
    """Шле кожне нове оголошення окремим повідомленням: з фото (якщо є),
    кнопкою-посиланням і бейджем 🏆, якщо це найдешевше серед нових."""
    for offer in reversed(new_offers):
        title = html_escape.escape(offer.get("title", "без назви"))
        url = offer.get("url", "")
        price, city = offer_price_and_city(offer)
        badge = "🏆 <b>НАЙВИГІДНІША ЦІНА СЕРЕД НОВИХ</b>\n" if offer.get("id") == best_id else ""
        caption = (
            f"{badge}"
            f"📱 <b>{title}</b>\n"
            f"💰 <b>{html_escape.escape(str(price))}</b>\n"
            f"📍 {html_escape.escape(str(city))}"
        )

        photo_url = extract_photo_url(offer)
        sent = False
        if photo_url:
            sent = send_telegram_photo(token, chat_id, photo_url, caption, url)
        if not sent:
            send_telegram_message(token, chat_id, caption, url)


def notify_price_drop(offer: dict[str, Any], old_price: float, new_price: float,
                       token: str, chat_id: str) -> None:
    title = html_escape.escape(offer.get("title", "без назви"))
    url = offer.get("url", "")
    _, city = offer_price_and_city(offer)
    drop = old_price - new_price
    caption = (
        f"🔥 <b>ЦІНА ВПАЛА!</b>\n"
        f"📱 <b>{title}</b>\n"
        f"💰 {old_price:.0f} грн → <b>{new_price:.0f} грн</b> (-{drop:.0f})\n"
        f"📍 {html_escape.escape(str(city))}"
    )
    photo_url = extract_photo_url(offer)
    sent = False
    if photo_url:
        sent = send_telegram_photo(token, chat_id, photo_url, caption, url)
    if not sent:
        send_telegram_message(token, chat_id, caption, url)


def send_summary(token: str, chat_id: str, total_active: int, cheapest: float | None) -> None:
    cheapest_line = f"💸 Найдешевше зараз: <b>{cheapest:.0f} грн</b>" if cheapest else "Поки що порожньо."
    text = (
        f"📊 <b>Підсумок перевірки</b>\n"
        f"Активних оголошень у категорії: <b>{total_active}</b>\n"
        f"{cheapest_line}"
    )
    send_telegram_message(token, chat_id, text)


def run_once(query: str, seen: dict[str, float], price_from: int | None, price_to: int | None,
              open_browser: bool = True, telegram_token: str | None = None,
              telegram_chat_id: str | None = None) -> dict[str, float]:
    try:
        offers = fetch_offers_via_browser(query, price_from=price_from, price_to=price_to)
    except Exception as e:
        print(f"[!] Помилка запиту через браузер: {e}", file=sys.stderr)
        return seen

    before = len(offers)
    offers = [o for o in offers if is_real_phone_listing(o.get("title", ""))]
    filtered_out = before - len(offers)
    if filtered_out:
        print(f"[i] Відсіяно {filtered_out} оголошень (чохли/скло/запчастини тощо).")

    # прив'язуємо кожному оголошенню числову ціну (для порівнянь і сортування)
    for offer in offers:
        offer["_numeric_price"] = parse_price_number(offer)

    new_offers = [o for o in offers if str(o.get("id")) not in seen]
    price_drops = []
    for offer in offers:
        oid = str(offer.get("id"))
        old_price = seen.get(oid)
        new_price = offer.get("_numeric_price")
        if oid in seen and old_price is not None and new_price is not None and new_price < old_price:
            price_drops.append((offer, old_price, new_price))

    if new_offers:
        print(f"\n=== Нові оголошення ({len(new_offers)}) ===")
        for offer in reversed(new_offers):
            print(format_offer(offer))
            print()

        priced = [o for o in new_offers if o.get("_numeric_price") is not None]
        best_id = min(priced, key=lambda o: o["_numeric_price"]).get("id") if priced else None

        if telegram_token and telegram_chat_id:
            notify_telegram(new_offers, telegram_token, telegram_chat_id, best_id=best_id)
        elif open_browser:
            write_and_open_report(new_offers)
    else:
        print(f"[{time.strftime('%H:%M:%S')}] нових оголошень немає ({len(offers)} у видачі).")

    if price_drops:
        print(f"[i] Зниження ціни: {len(price_drops)} оголошень.")
        if telegram_token and telegram_chat_id:
            for offer, old_price, new_price in price_drops:
                notify_price_drop(offer, old_price, new_price, telegram_token, telegram_chat_id)

    all_prices = [o["_numeric_price"] for o in offers if o.get("_numeric_price") is not None]
    if telegram_token and telegram_chat_id and offers:
        send_summary(telegram_token, telegram_chat_id, len(offers),
                      min(all_prices) if all_prices else None)

    for offer in offers:
        oid = str(offer.get("id"))
        if oid and oid != "None":
            seen[oid] = offer.get("_numeric_price")

    return seen


def main() -> None:
    parser = argparse.ArgumentParser(description="Моніторинг свіжих iPhone на OLX.ua (Playwright)")
    parser.add_argument("--query", default="iphone xs", help="пошуковий запит")
    parser.add_argument("--interval", type=int, default=60, help="інтервал опитування в секундах")
    parser.add_argument("--once", action="store_true", help="виконати один прохід і вийти")
    parser.add_argument("--price-from", type=int, default=None, help="мінімальна ціна, грн")
    parser.add_argument("--price-to", type=int, default=1500, help="максимальна ціна, грн")
    parser.add_argument("--reset", action="store_true", help="скинути список бачених ID перед запуском")
    parser.add_argument("--no-browser", action="store_true",
                         help="не відкривати браузер автоматично при нових оголошеннях")
    parser.add_argument("--telegram-token", default=os.environ.get("TELEGRAM_BOT_TOKEN"),
                         help="токен Telegram-бота (або env TELEGRAM_BOT_TOKEN)")
    parser.add_argument("--telegram-chat-id", default=os.environ.get("TELEGRAM_CHAT_ID"),
                         help="chat_id куди слати (або env TELEGRAM_CHAT_ID)")
    args = parser.parse_args()

    if args.reset and SEEN_FILE.exists():
        SEEN_FILE.unlink()

    seen = load_seen_ids()
    open_browser = not args.no_browser

    try:
        if args.once:
            seen = run_once(args.query, seen, args.price_from, args.price_to, open_browser,
                             args.telegram_token, args.telegram_chat_id)
            save_seen_ids(seen)
        else:
            print(f"Моніторинг запущено: query='{args.query}', інтервал={args.interval}с. Ctrl+C для виходу.")
            while True:
                seen = run_once(args.query, seen, args.price_from, args.price_to, open_browser,
                                 args.telegram_token, args.telegram_chat_id)
                save_seen_ids(seen)
                time.sleep(args.interval)
    except KeyboardInterrupt:
        print("\nЗупинено.")
        save_seen_ids(seen)


if __name__ == "__main__":
    main()

