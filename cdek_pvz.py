import re
import requests
from playwright.sync_api import sync_playwright


def _extract_city_name(city_full: str) -> str:
    """Из 'Радужный, Владимирская область' оставляет 'Радужный'."""
    return (city_full or "").split(",")[0].strip()


def _extract_region_stems(city_full: str) -> list[str]:
    """Из 'Радужный, Владимирская область' вытаскивает основу региона ['владимир']."""
    parts = [p.strip() for p in (city_full or "").split(",") if p.strip()]
    if len(parts) < 2:
        return []
    stop = {
        "россия", "рф", "область", "обл", "край", "республика", "респ",
        "городской", "округ", "г", "о", "го", "район", "р-н", "рн",
        "административный", "автономный", "город", "поселок", "посёлок",
        "рабочий", "рп", "дачный", "микрорайон", "мкр",
    }
    raw_region = " ".join(parts[1:]).lower().replace("ё", "е")
    tokens = re.findall(r"[a-zа-я0-9]+", raw_region)
    stems = []
    for tok in tokens:
        if tok in stop or len(tok) < 3:
            continue
        stem = re.sub(r"(ская|ский|ское|ской|ского|скому|ая|ый|ий|ое|ой|ие)$", "", tok)
        if len(stem) < 4:
            stem = tok[:5] if len(tok) > 5 else tok
        if stem not in stems:
            stems.append(stem)
    return stems


def _normalize_text(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").lower().replace("ё", "е")).strip()


def _matches_city(item: dict, target_city_norm: str) -> bool:
    if not target_city_norm:
        return True
    city_field = _normalize_text(item.get("city", ""))
    addr_field = _normalize_text(item.get("full_address", "") or item.get("address", ""))
    if city_field:
        return target_city_norm in city_field or city_field in target_city_norm
    return target_city_norm in addr_field


def _filter_by_region(items: list[dict], region_stems: list[str]) -> list[dict]:
    """
    Если указана область (например, 'Владимирская область') и среди найденных ПВЗ
    есть пункты этой области — оставляет только их (отсекая ХМАО и другие регионы-тёзки).
    """
    if not items or not region_stems:
        return items
    matched = []
    for it in items:
        hay = _normalize_text(f"{it.get('region', '')} {it.get('full_address', '')} {it.get('city', '')}")
        if any(st in hay for st in region_stems):
            matched.append(it)
    return matched if matched else items


def _parse_pvz_list(raw_items: list, target_city_norm: str = "") -> list[dict]:
    result = []
    seen = set()
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        code = str(item.get("code") or item.get("Code") or "").strip()
        loc = item.get("location") or {}
        city = str(
            loc.get("city")
            or item.get("city")
            or item.get("City")
            or item.get("cityName")
            or ""
        ).strip()
        region = str(
            loc.get("region")
            or item.get("regionName")
            or item.get("RegionName")
            or item.get("region")
            or ""
        ).strip()
        full_address = str(
            loc.get("address_full")
            or item.get("fullAddress")
            or item.get("FullAddress")
            or ""
        ).strip()
        address = (
            loc.get("address")
            or item.get("address")
            or item.get("Address")
            or full_address
            or ""
        ).strip()
        if not address and not code:
            continue

        raw_type = str(item.get("type") or item.get("Type") or "PVZ").upper()
        pvz_type = "Постамат" if "POSTAMAT" in raw_type or "ПОСТАМАТ" in raw_type else "Пункт выдачи"
        work_time = str(item.get("work_time") or item.get("workTime") or item.get("WorkTime") or "").strip()

        parsed_item = {
            "code": code,
            "city": city,
            "region": region,
            "full_address": full_address,
            "type": pvz_type,
            "address": address,
            "work_time": work_time,
        }

        if target_city_norm and not _matches_city(parsed_item, target_city_norm):
            continue

        key = code or f"{city}_{region}_{address}"
        if key in seen:
            continue
        seen.add(key)
        result.append(parsed_item)
    return result


def fetch_cdek_pvz(city_full: str) -> tuple[list[dict], str]:
    """Загружает пункты выдачи и постаматы СДЭК строго для указанного города и области."""
    city = _extract_city_name(city_full)
    if not city:
        return [], "Укажи город получателя."

    target_norm = _normalize_text(city)
    region_stems = _extract_region_stems(city_full)
    display_label = city_full.strip() if region_stems else city

    # 1. Быстрая попытка через публичный эндпоинт СДЭК с фильтрацией по городу и области
    try:
        resp = requests.get(
            "https://integration.cdek.ru/pvzlist/v1/json",
            params={"cityName": city, "type": "ALL"},
            timeout=10,
            headers={"User-Agent": "Mozilla/5.0"},
        )
        if resp.status_code == 200:
            data = resp.json()
            raw = data.get("pvz") if isinstance(data, dict) else data
            if isinstance(raw, list) and raw:
                parsed = _parse_pvz_list(raw, target_city_norm=target_norm)
                parsed = _filter_by_region(parsed, region_stems)
                if parsed:
                    return parsed, f"Загружено {len(parsed)} пунктов ({display_label})"
    except Exception:
        pass

    # 2. Резервный способ: подтягиваем список ПВЗ с сайта cdek.ru для нужного города и области
    collected = []
    try:
        with sync_playwright() as p:
            try:
                browser = p.chromium.launch(channel="chrome", headless=True)
            except Exception:
                browser = p.chromium.launch(headless=True)

            page = browser.new_page(
                user_agent=(
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
                )
            )

            def handle_response(response):
                try:
                    url = response.url.lower()
                    if any(k in url for k in ("office", "pvz", "deliverypoint")):
                        ct = response.headers.get("content-type", "")
                        if "json" in ct:
                            body = response.json()
                            if isinstance(body, list):
                                collected.extend(_parse_pvz_list(body, target_city_norm=target_norm))
                            elif isinstance(body, dict):
                                for k in ("data", "items", "pvz", "offices", "deliverypoints"):
                                    if isinstance(body.get(k), list):
                                        collected.extend(_parse_pvz_list(body[k], target_city_norm=target_norm))
                except Exception:
                    pass

            page.on("response", handle_response)
            page.goto("https://www.cdek.ru/ru/offices", wait_until="domcontentloaded", timeout=25000)
            page.wait_for_timeout(2000)

            search_inp = page.locator("input[placeholder*='город' i], input[placeholder*='адрес' i]").first
            if search_inp.is_visible(timeout=3000):
                search_inp.click()
                search_inp.fill(city_full.strip() if region_stems else city)
                page.wait_for_timeout(1500)
                page.keyboard.press("ArrowDown")
                page.keyboard.press("Enter")
                page.wait_for_timeout(3000)

            browser.close()
    except Exception as e:
        return [], f"Не удалось подгрузить ПВЗ автоматически ({e}). Можно ввести адрес/код ПВЗ вручную."

    if collected:
        unique = {}
        for item in collected:
            unique[item["code"] or item["address"]] = item
        items = _filter_by_region(list(unique.values()), region_stems)
        return items, f"Загружено {len(items)} пунктов ({display_label})"

    return [], f"Пункты для города «{display_label}» не найдены — проверь город получателя или впиши адрес/код ПВЗ вручную."
