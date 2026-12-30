import datetime
import json
import os
import re
import threading
import time
from typing import Callable
from playwright.sync_api import sync_playwright, Page
from storage import DOWNLOADS_DIR, add_history_entry, get_app_dir, load_history
from printer import print_pdf_silent

CDEK_URL = "https://lk.cdek.ru/"
PROFILE_DIR = os.path.join(get_app_dir(), "cdek_profile")
COOKIES_FILE = os.path.join(get_app_dir(), "cdek_cookies.json")

_OCR_INSTANCE = None
_OCR_LOCK = threading.Lock()
_SLOT_LOCK = threading.Lock()
_BUSY_SLOTS: set[int] = set()
_COOKIES_LOCK = threading.Lock()
_PRINT_LOCK = threading.Lock()
_HISTORY_LOCK = threading.Lock()
_TRACK_LOCK = threading.Lock()
_CLAIMED_TRACKS: dict[str, float] = {}


def _acquire_profile_slot() -> tuple[int, str]:
    """
    Выделяет свободный слот профиля браузера для параллельных окон:
    слот 1 использует основной cdek_profile, слоты 2, 3... — cdek_profile_2, cdek_profile_3...
    """
    with _SLOT_LOCK:
        slot = 1
        while slot in _BUSY_SLOTS:
            slot += 1
        _BUSY_SLOTS.add(slot)
    profile_path = PROFILE_DIR if slot == 1 else f"{PROFILE_DIR}_{slot}"
    os.makedirs(profile_path, exist_ok=True)
    return slot, profile_path


def _release_profile_slot(slot: int) -> None:
    with _SLOT_LOCK:
        _BUSY_SLOTS.discard(slot)


def _save_shared_cookies(context) -> None:
    """Сохраняет cookies авторизованной сессии для подхвата параллельными окнами."""
    try:
        cookies = context.cookies()
        if not cookies:
            return
        with _COOKIES_LOCK:
            with open(COOKIES_FILE, "w", encoding="utf-8") as f:
                json.dump(cookies, f, ensure_ascii=False)
    except Exception:
        pass


def _seed_shared_cookies(context) -> None:
    """Подгружает общие cookies в дополнительное окно, чтобы ускорить вход."""
    try:
        with _COOKIES_LOCK:
            if not os.path.isfile(COOKIES_FILE):
                return
            with open(COOKIES_FILE, "r", encoding="utf-8") as f:
                raw_cookies = json.load(f)
        if not isinstance(raw_cookies, list) or not raw_cookies:
            return
        cleaned = []
        for c in raw_cookies:
            if not isinstance(c, dict) or not c.get("name") or not c.get("domain"):
                continue
            item = {
                "name": str(c["name"]),
                "value": str(c.get("value", "")),
                "domain": str(c["domain"]),
                "path": str(c.get("path", "/")),
            }
            if isinstance(c.get("expires"), (int, float)) and c["expires"] > 0:
                item["expires"] = c["expires"]
            if isinstance(c.get("httpOnly"), bool):
                item["httpOnly"] = c["httpOnly"]
            if isinstance(c.get("secure"), bool):
                item["secure"] = c["secure"]
            if c.get("sameSite") in ("Strict", "Lax", "None"):
                item["sameSite"] = c["sameSite"]
            cleaned.append(item)
        if cleaned:
            context.add_cookies(cleaned)
    except Exception:
        pass


def _load_history_tracks_unlocked() -> set[str]:
    tracks: set[str] = set()
    try:
        for item in load_history():
            if isinstance(item, dict):
                tr = str(item.get("track") or "").strip()
                if tr:
                    tracks.add(tr)
    except Exception:
        pass
    return tracks


def _load_known_tracks() -> set[str]:
    """Возвращает все треки, уже записанные в history.json и занятые в текущей сессии (24 часа)."""
    with _HISTORY_LOCK:
        tracks = _load_history_tracks_unlocked()
    with _TRACK_LOCK:
        now_ts = time.time()
        expired = [k for k, ts in _CLAIMED_TRACKS.items() if now_ts - ts > 86400]
        for k in expired:
            _CLAIMED_TRACKS.pop(k, None)
        tracks.update(_CLAIMED_TRACKS.keys())
    return tracks


def _read_visible_order_tracks(page: Page) -> set[str]:
    """Считывает треки, уже видимые на странице «Список заказов» до оформления нового заказа."""
    try:
        found = page.evaluate(
            """() => {
                const rows = Array.from(document.querySelectorAll('tbody tr, [class*="order-row" i], [class*="table-row" i]'))
                    .filter(r => r.offsetParent !== null);
                const out = [];
                for (const r of rows.slice(0, 30)) {
                    const m = (r.innerText || '').match(/\\b(\\d{9,12})\\b/);
                    if (m) out.push(m[1]);
                }
                return out;
            }"""
        )
        if isinstance(found, list):
            return {str(x).strip() for x in found if str(x).strip()}
    except Exception:
        pass
    return set()


def _extract_track_from_json(obj, depth: int = 0) -> str:
    """Извлекает номер созданного заказа СДЭК из JSON-ответа API."""
    if depth > 6 or obj is None:
        return ""
    if isinstance(obj, dict):
        priority_keys = (
            "cdeknumber",
            "cdek_number",
            "ordernumber",
            "order_number",
            "cdekordernumber",
            "waybillnumber",
            "tracknumber",
            "number",
        )
        lower_map = {str(k).lower(): v for k, v in obj.items()}
        for pk in priority_keys:
            if pk in lower_map and lower_map[pk] is not None:
                val = str(lower_map[pk]).strip()
                if re.fullmatch(r"\d{9,12}", val) and val != "5408154542":
                    if pk == "number" and val.startswith(("79", "89", "7495", "7499")):
                        continue
                    return val
        for v in obj.values():
            res = _extract_track_from_json(v, depth + 1)
            if res:
                return res
    elif isinstance(obj, list):
        for item in obj[:10]:
            res = _extract_track_from_json(item, depth + 1)
            if res:
                return res
    return ""


def _collect_order_meta_from_json(obj, out_map: dict[str, str], depth: int = 0) -> None:
    """Собирает из JSON списка заказов СДЭК соответствие {трек: текст_заказа} для сверки получателя."""
    if depth > 6 or obj is None:
        return
    if isinstance(obj, dict):
        track = ""
        lower_map = {str(k).lower(): v for k, v in obj.items()}
        for pk in ("cdeknumber", "cdek_number", "ordernumber", "order_number", "cdekordernumber", "number"):
            val = lower_map.get(pk)
            if val is not None:
                s = str(val).strip()
                if re.fullmatch(r"\d{9,12}", s) and s != "5408154542":
                    if pk == "number" and s.startswith(("79", "89", "7495", "7499")):
                        continue
                    track = s
                    break
        if track:
            try:
                blob = json.dumps(obj, ensure_ascii=False).lower()
                if len(blob) > len(out_map.get(track, "")):
                    out_map[track] = blob
            except Exception:
                pass
        for v in obj.values():
            if isinstance(v, (dict, list)):
                _collect_order_meta_from_json(v, out_map, depth + 1)
    elif isinstance(obj, list):
        for item in obj[:40]:
            if isinstance(item, (dict, list)):
                _collect_order_meta_from_json(item, out_map, depth + 1)


def _meta_matches_order(meta_text: str, order: dict) -> bool:
    """
    Проверяет, что заказ в СДЭК действительно принадлежит этому получателю (а не чужому).
    Если в метаданных СДЭК есть данные получателя/телефона/ПВЗ и НИ ОДНО не совпало — возвращает False (жёсткий блок).
    """
    if not meta_text:
        return True
    low = meta_text.lower().replace("ё", "е")

    has_recipient_info = any(
        k in low for k in ("recipient", "receiver", "fio", "phone", "contragent", "deliverypoint", "pvz", "address")
    )
    if not has_recipient_info:
        return True

    phone_digits = re.sub(r"\D", "", str(order.get("recipient_phone") or ""))
    if len(phone_digits) >= 4 and phone_digits[-4:] in low:
        return True

    pvz_code = (order.get("pvz_code") or "").strip().lower()
    if len(pvz_code) >= 3 and re.search(r"(^|[^a-zа-я0-9])" + re.escape(pvz_code) + r"([^a-zа-я0-9]|$)", low):
        return True

    stop = {"ооо", "зао", "оао", "пао", "ип", "нпо", "нпп", "нпф", "нтц", "физ", "лицо"}
    names_blob = f"{order.get('recipient_company') or ''} {order.get('recipient_fio') or ''}".lower().replace("ё", "е")
    words = [w for w in re.findall(r"[а-яa-z]{4,}", names_blob) if w not in stop]
    if any(w[:5] in low for w in words):
        return True

    if not words and len(phone_digits) < 4 and len(pvz_code) < 3:
        return True

    return False


def _read_form_validation_errors(page: Page) -> list[str]:
    """Собирает видимые ошибки валидации на форме создания заказа СДЭК."""
    try:
        errs = page.evaluate(
            """() => {
                const els = Array.from(document.querySelectorAll(
                    '[role="alert"], [class*="error" i], [class*="invalid" i], [class*="danger" i], .ant-form-item-explain-error'
                ));
                const seen = new Set();
                const out = [];
                for (const el of els) {
                    if (el.offsetParent === null) continue;
                    const txt = (el.innerText || el.textContent || '').replace(/\\s+/g, ' ').trim();
                    if (!txt || txt.length < 3 || txt.length > 180) continue;
                    if (el.children.length > 3) continue;
                    if (!seen.has(txt)) {
                        seen.add(txt);
                        out.push(txt);
                    }
                    if (out.length >= 5) break;
                }
                return out;
            }"""
        )
        return errs if isinstance(errs, list) else []
    except Exception:
        return []


def _submit_order_and_verify(
    page: Page,
    known_tracks: set[str],
    log: Callable[[str], None],
) -> tuple[bool, str]:
    """
    Нажимает «СОЗДАТЬ ЗАКАЗ» и ЖЁСТКО проверяет, что заказ действительно ушёл в СДЭК:
    перехватывает трек-номер из ответа API, ловит неактивную кнопку, ошибки HTTP 4xx/5xx
    и новые ошибки валидации на форме. При любом сбое запрещает переход к печати.
    """
    captured = {"track": "", "http_err": "", "ok_post": False}

    def on_response(response):
        try:
            req = response.request
            if req.method not in ("POST", "PUT"):
                return
            url = (response.url or "").lower()
            if "cdek.ru" not in url:
                return
            if any(skip in url for skip in ("history", "tariff", "calc", "pvz", "office", "city", "suggest", "metric", "analytics", "auth", "token", "check")):
                return
            status = response.status
            ct = (response.headers.get("content-type") or "").lower()
            if status >= 400:
                msg = f"HTTP {status}"
                if "json" in ct:
                    try:
                        body = response.json()
                        msg = f"HTTP {status}: {str(body)[:180]}"
                    except Exception:
                        pass
                captured["http_err"] = msg
                return
            if 200 <= status < 300 and "json" in ct:
                body = response.json()
                tr = _extract_track_from_json(body)
                if tr and tr not in known_tracks:
                    captured["track"] = tr
                    captured["ok_post"] = True
                elif isinstance(body, dict) and (body.get("uuid") or body.get("id") or body.get("orderId") or body.get("entity")):
                    captured["ok_post"] = True
        except Exception:
            pass

    initial_errors = set(_read_form_validation_errors(page))
    start_url = (page.url or "").lower()
    page.on("response", on_response)
    try:
        btn = None
        for locator_try in (
            lambda: page.get_by_role("button", name=re.compile(r"создать\s+заказ", re.IGNORECASE)).last,
            lambda: page.locator("button:has-text('СОЗДАТЬ ЗАКАЗ')").last,
            lambda: page.get_by_text("СОЗДАТЬ ЗАКАЗ", exact=False).last,
        ):
            try:
                cand = locator_try()
                if cand.is_visible(timeout=1500):
                    btn = cand
                    break
            except Exception:
                continue

        if btn is None:
            log("[ОШИБКА] Кнопка «СОЗДАТЬ ЗАКАЗ» не найдена — заказ НЕ проведён и НЕ распечатан!")
            return False, ""

        try:
            btn.scroll_into_view_if_needed(timeout=2000)
            if btn.is_disabled(timeout=500):
                errs = _read_form_validation_errors(page)
                err_info = "; ".join(errs) if errs else "не заполнено обязательное поле"
                log(f"[ОШИБКА] Кнопка «СОЗДАТЬ ЗАКАЗ» неактивна — заказ НЕ проведён ({err_info})!")
                return False, ""
        except Exception:
            pass

        try:
            btn.click(timeout=5000)
        except Exception as e:
            log(f"[ОШИБКА] Не удалось нажать «СОЗДАТЬ ЗАКАЗ»: {e}")
            return False, ""

        deadline = time.time() + 14.0
        saw_new_err_at = None
        while time.time() < deadline:
            page.wait_for_timeout(500)

            if captured["track"]:
                log(f"-> СДЭК подтвердил создание заказа: {captured['track']}")
                page.wait_for_timeout(1500)
                return True, captured["track"]

            cur_url = (page.url or "").lower()
            if cur_url != start_url and any(tok in cur_url for tok in ("order-history", "/order/", "/orders/", "success")):
                m_url = re.search(r"/orders?/(\d{9,12})", cur_url)
                url_track = m_url.group(1) if m_url and m_url.group(1) not in known_tracks else ""
                log(f"-> Переход после создания заказа подтверждён{f' (трек {url_track})' if url_track else ''}.")
                page.wait_for_timeout(1500)
                return True, url_track

            try:
                page_check = page.evaluate(
                    """(knownArr) => {
                        const known = new Set(knownArr || []);
                        const txt = (document.body && document.body.innerText) || '';
                        const low = txt.toLowerCase();
                        const hasSuccess = (
                            low.includes('заказ успешно создан') ||
                            low.includes('заказ создан') ||
                            low.includes('накладная создана') ||
                            low.includes('перейти к списку заказов')
                        );
                        if (hasSuccess) {
                            const matches = txt.match(/\\b\\d{9,12}\\b/g) || [];
                            for (const m of matches) {
                                if (!known.has(m) && m !== '5408154542') return {ok: true, track: m};
                            }
                            return {ok: true, track: ''};
                        }
                        return {ok: false, track: ''};
                    }""",
                    list(known_tracks),
                )
                if isinstance(page_check, dict) and page_check.get("ok"):
                    tr = str(page_check.get("track") or "")
                    log(f"-> СДЭК показал подтверждение создания заказа{f': {tr}' if tr else ''}.")
                    page.wait_for_timeout(1500)
                    return True, tr
            except Exception:
                pass

            if captured["http_err"]:
                log(f"[ОШИБКА] СДЭК отклонил создание заказа ({captured['http_err']})! Печать запрещена.")
                return False, ""

            if captured["ok_post"] and (deadline - time.time()) <= 10.0:
                log("-> Сервер СДЭК принял запрос на создание заказа.")
                page.wait_for_timeout(1500)
                return True, ""

            if not captured["ok_post"] and (deadline - time.time()) <= 10.0:
                cur_errs = [e for e in _read_form_validation_errors(page) if e not in initial_errors]
                if cur_errs:
                    if saw_new_err_at is None:
                        saw_new_err_at = time.time()
                    elif time.time() - saw_new_err_at >= 1.5:
                        log(f"[ОШИБКА] Заказ НЕ проведён — ошибки на форме СДЭК: {'; '.join(cur_errs)}")
                        return False, ""

        new_errs = [e for e in _read_form_validation_errors(page) if e not in initial_errors]
        if new_errs:
            log(f"[ОШИБКА] Заказ НЕ проведён — ошибки на форме СДЭК: {'; '.join(new_errs)}")
            return False, ""

        log("-> Проверяю «Список заказов» СДЭК — приму ТОЛЬКО гарантированно новый трек этого получателя...")
        return True, ""
    finally:
        try:
            page.remove_listener("response", on_response)
        except Exception:
            pass


def _get_captcha_ocr(log: Callable[[str], None]):
    """Потокобезопасно инициализирует локальную нейросеть ddddocr для распознавания капчи."""
    global _OCR_INSTANCE
    with _OCR_LOCK:
        if _OCR_INSTANCE is not None:
            return _OCR_INSTANCE
        try:
            from PIL import Image
            if not hasattr(Image, "ANTIALIAS"):
                Image.ANTIALIAS = Image.Resampling.LANCZOS
        except Exception:
            pass
        try:
            import ddddocr
            _OCR_INSTANCE = ddddocr.DdddOcr(show_ad=False)
            return _OCR_INSTANCE
        except Exception as e:
            log(f"[ВНИМАНИЕ] Не удалось загрузить автокапчу ddddocr: {e}")
            return None


def _capture_captcha_png(page: Page, captcha_input, log: Callable[[str], None]) -> tuple[bytes | None, dict | None]:
    """
    Находит картинку капчи (svg, img, canvas) над полем ввода и снимает её в PNG.
    Если тег скрыт — вырезает область прямо над полем «Введите текст с картинки».
    """
    try:
        inp_box = captcha_input.bounding_box()
    except Exception:
        inp_box = None

    if inp_box:
        best_el = None
        best_dist = 10**9
        for tag in ("svg", "img", "canvas"):
            locs = page.locator(tag)
            try:
                cnt = locs.count()
            except Exception:
                cnt = 0
            for i in range(cnt):
                el = locs.nth(i)
                try:
                    if not el.is_visible(timeout=150):
                        continue
                    b = el.bounding_box()
                    if not b:
                        continue
                    if b["width"] < 55 or b["width"] > 420 or b["height"] < 20 or b["height"] > 150:
                        continue
                    if b["y"] + b["height"] <= inp_box["y"] + 15 and b["y"] >= inp_box["y"] - 160:
                        if b["x"] + b["width"] > inp_box["x"] and b["x"] < inp_box["x"] + inp_box["width"]:
                            dist = abs(inp_box["y"] - (b["y"] + b["height"]))
                            if dist < best_dist:
                                best_dist = dist
                                best_el = (el, b)
                except Exception:
                    continue

        if best_el is not None:
            el, b = best_el
            try:
                return el.screenshot(type="png"), b
            except Exception:
                pass

        try:
            clip_x = max(0.0, inp_box["x"] + 12.0)
            clip_y = max(0.0, inp_box["y"] - 86.0)
            clip_w = max(100.0, inp_box["width"] - 68.0)
            clip_h = 80.0
            clip_box = {"x": clip_x, "y": clip_y, "width": clip_w, "height": clip_h}
            png = page.screenshot(type="png", clip=clip_box)
            return png, clip_box
        except Exception as e:
            log(f"-> Не удалось снять область капчи: {e}")

    return None, None


def _click_captcha_refresh(page: Page, img_box: dict | None) -> None:
    """Нажимает кнопку обновления капчи (стрелка ↻ справа от картинки)."""
    if not img_box:
        return
    try:
        page.evaluate(
            """({rx, cy}) => {
                const btns = Array.from(document.querySelectorAll('button, [role="button"], a, svg, div'));
                let best = null;
                let bestDist = 1e9;
                for (const el of btns) {
                    if (el.offsetParent === null) continue;
                    const r = el.getBoundingClientRect();
                    if (r.width < 12 || r.width > 65 || r.height < 12 || r.height > 65) continue;
                    const cx = r.left + r.width / 2;
                    const ey = r.top + r.height / 2;
                    if (cx > rx - 10 && cx < rx + 180 && Math.abs(ey - cy) < 45) {
                        const d = Math.hypot(cx - rx, ey - cy);
                        if (d < bestDist) {
                            bestDist = d;
                            best = el;
                        }
                    }
                }
                if (best) best.click();
            }""",
            {"rx": img_box["x"] + img_box["width"], "cy": img_box["y"] + img_box["height"] / 2},
        )
    except Exception:
        pass


def _resolve_pickup_slot(
    date_str: str,
    time_from: str,
    time_to: str,
    log: Callable[[str], None],
) -> tuple[str, str, str]:
    """
    Если забор сегодня и текущее время уже дошло до начала слота или прошло его —
    сдвигает старт вверх с шагом 30 минут и сохраняет длительность (минимум 3 часа).
    """
    now = datetime.datetime.now()
    today = now.date()

    try:
        target_date = datetime.datetime.strptime((date_str or "").strip(), "%d.%m.%Y").date()
    except Exception:
        target_date = today

    def _to_min(val: str, default_m: int) -> int:
        try:
            h, m = map(int, (val or "").strip().split(":"))
            if 0 <= h <= 23 and 0 <= m <= 59:
                return h * 60 + m
        except Exception:
            pass
        return default_m

    def _fmt(m: int) -> str:
        return f"{m // 60:02d}:{m % 60:02d}"

    start_m = _to_min(time_from, 12 * 60)
    end_m = _to_min(time_to, 15 * 60)
    duration = max(180, end_m - start_m)

    if target_date <= today:
        target_date = today
        now_m = now.hour * 60 + now.minute
        if now_m >= start_m:
            next_start = ((now_m // 30) + 1) * 30
            next_end = next_start + duration
            if next_end > 21 * 60:
                target_date = today + datetime.timedelta(days=1)
                next_start = 12 * 60
                next_end = 15 * 60
                log(
                    f"-> Текущее время {now.strftime('%H:%M')} — переношу забор на завтра "
                    f"{target_date.strftime('%d.%m.%Y')} 12:00-15:00"
                )
            else:
                log(
                    f"-> Автосдвиг времени забора (сейчас {now.strftime('%H:%M')}): "
                    f"{_fmt(next_start)} - {_fmt(next_end)}"
                )
            return target_date.strftime("%d.%m.%Y"), _fmt(next_start), _fmt(next_end)

    return target_date.strftime("%d.%m.%Y"), _fmt(start_m), _fmt(start_m + duration)


def _close_autocomplete(page: Page) -> None:
    """Закрывает всплывающие подсказки автозаполнения (ФИО/компании), чтобы они не перекрывали поле «Телефон»."""
    try:
        page.keyboard.press("Escape")
        page.wait_for_timeout(150)
        page.evaluate("() => { if (document.activeElement && document.activeElement.blur) document.activeElement.blur(); }")
        page.wait_for_timeout(150)
    except Exception:
        pass


def _ensure_old_design(page: Page, log: Callable[[str], None]) -> bool:
    """
    Если СДЭК открыл новый дизайн (/delivery/desktop с кнопкой «Вернуть старый дизайн»),
    автоматически переключает обратно на классическую форму «О заказе».
    """
    try:
        url = (page.url or "").lower()
        btn_loc = page.get_by_text("Вернуть старый дизайн", exact=False).first
        is_new_design = ("/delivery/desktop" in url) or btn_loc.is_visible(timeout=500)
        if not is_new_design:
            return False

        log("-> СДЭК открыл новый дизайн — нажимаю «Вернуть старый дизайн»...")
        clicked = False
        try:
            if btn_loc.is_visible(timeout=1500):
                btn_loc.scroll_into_view_if_needed(timeout=1500)
                btn_loc.click(force=True, timeout=3000)
                clicked = True
        except Exception:
            pass

        if not clicked:
            clicked = bool(
                page.evaluate(
                    """() => {
                        const els = Array.from(document.querySelectorAll('button, a, div, span'));
                        for (const el of els) {
                            if (el.offsetParent === null || el.children.length > 3) continue;
                            const t = (el.innerText || el.textContent || '').toLowerCase();
                            if (t.includes('вернуть старый дизайн')) {
                                el.click();
                                return true;
                            }
                        }
                        return false;
                    }"""
                )
            )

        if clicked:
            page.wait_for_timeout(1500)
            for confirm_txt in ("Вернуть старый дизайн", "Перейти", "Пропустить", "Да", "Хорошо"):
                try:
                    cbtn = page.get_by_role("button", name=re.compile(confirm_txt, re.IGNORECASE)).last
                    if cbtn.is_visible(timeout=400):
                        cbtn.click(force=True, timeout=2000)
                        page.wait_for_timeout(1000)
                        break
                except Exception:
                    pass
            return True
    except Exception:
        pass
    return False


def _section_prefix(section_title: str) -> list[str]:
    """Возвращает XPath-префиксы заголовка секции (минуя левое меню навигации)."""
    return [
        f"//*[self::h1 or self::h2 or self::h3 or self::h4][normalize-space(.)='{section_title}']",
        f"(//*[normalize-space(.)='{section_title}'])[last()]",
    ]


def _fill_locator(loc, value: str, clear: bool = True, press_tab: bool = False) -> bool:
    try:
        loc.scroll_into_view_if_needed(timeout=2000)
        if not loc.is_visible(timeout=1500):
            return False
        loc.click()
        if clear:
            loc.press("ControlOrMeta+A")
            loc.press("Backspace")
        loc.fill(str(value))
        if press_tab:
            loc.press("Tab")
        return True
    except Exception:
        return False


def _fill_after_label(
    page: Page,
    field_text: str,
    value: str,
    section_title: str | None = None,
    tag: str = "input",
    press_tab: bool = False,
) -> bool:
    """Находит первое активное поле ввода строго после подписи field_text (с учётом переносов строк)."""
    if not value:
        return False

    cond = (
        "not(@type='hidden') and not(@type='checkbox') and not(@type='radio') and not(@disabled) and not(@readonly)"
        if tag == "input"
        else "not(@disabled)"
    )
    xpaths = []
    if section_title:
        for pref in _section_prefix(section_title):
            xpaths.append(
                f"xpath={pref}/following::*[contains(normalize-space(.), '{field_text}') and not(descendant::input)][1]/following::{tag}[{cond}][1]"
            )
            xpaths.append(
                f"xpath={pref}/following::*[contains(text(), '{field_text}')][1]/following::{tag}[{cond}][1]"
            )
    else:
        xpaths.append(
            f"xpath=//*[contains(normalize-space(.), '{field_text}') and not(descendant::input)][1]/following::{tag}[{cond}][1]"
        )
        xpaths.append(f"xpath=//*[contains(text(), '{field_text}')][1]/following::{tag}[{cond}][1]")

    for xp in xpaths:
        if _fill_locator(page.locator(xp).first, value, press_tab=press_tab):
            return True
    return False


def _fill_cargo_description(page: Page, description: str, log: Callable[[str], None]) -> bool:
    """Железобетонно заполняет '* Описание груза' (и input, и textarea)."""
    desc = (description or "ПЛАТЫ").strip()

    try:
        found = page.evaluate(
            """() => {
                const all = Array.from(document.querySelectorAll('*'));
                const labelEl = all.find(el => {
                    if (el.children.length > 2) return false;
                    const t = (el.innerText || el.textContent || '').replace(/\\s+/g, ' ').trim().toLowerCase();
                    return t.includes('описание') && t.includes('груза');
                });
                if (!labelEl) return false;

                let parent = labelEl.parentElement;
                for (let i = 0; i < 5 && parent; i++) {
                    const field = parent.querySelector('input:not([type="hidden"]):not([type="checkbox"]):not([type="radio"]):not([disabled]), textarea:not([disabled])');
                    if (field && field.offsetParent !== null) {
                        field.scrollIntoView({block: 'center'});
                        field.focus();
                        field.click();
                        return true;
                    }
                    parent = parent.parentElement;
                }
                return false;
            }"""
        )
        if found:
            page.wait_for_timeout(200)
            page.keyboard.press("ControlOrMeta+A")
            page.keyboard.press("Backspace")
            page.keyboard.type(desc, delay=35)
            page.keyboard.press("Tab")
            page.wait_for_timeout(400)
            log(f"-> Описание груза вписано: {desc}")
            return True
    except Exception:
        pass

    try:
        for _ in range(5):
            page.keyboard.press("Tab")
            page.wait_for_timeout(150)
            is_target = page.evaluate(
                """() => {
                    const el = document.activeElement;
                    if (!el) return false;
                    const tag = el.tagName;
                    if (tag !== 'INPUT' && tag !== 'TEXTAREA') return false;
                    const t = (el.type || '').toLowerCase();
                    if (t === 'checkbox' || t === 'radio' || t === 'button') return false;
                    return (el.value || '').trim() === '';
                }"""
            )
            if is_target:
                page.keyboard.type(desc, delay=35)
                page.keyboard.press("Tab")
                page.wait_for_timeout(400)
                log(f"-> Описание груза вписано (через Tab): {desc}")
                return True
    except Exception:
        pass

    for tag in ("input", "textarea"):
        if _fill_after_label(page, "Описание", desc, section_title="Товары", tag=tag, press_tab=True):
            log(f"-> Описание груза вписано ({tag}): {desc}")
            return True

    log("[ВНИМАНИЕ] Не удалось найти поле «Описание груза»!")
    return False


def _select_tariff_door_to_pvz(page: Page, tariff_name: str, log: Callable[[str], None]) -> None:
    """Жёстко выбирает: Откуда = КУРЬЕР ЗАБЕРЁТ ПО АДРЕСУ, Куда = В ПВЗ, и проверяет переход на дверь-склад."""
    log("8. Выбираю тариф: КУРЬЕР ЗАБЕРЁТ ПО АДРЕСУ -> В ПВЗ...")

    def _click_by_regex(pattern_str: str) -> bool:
        rx = re.compile(pattern_str, re.IGNORECASE)
        try:
            loc = page.get_by_text(rx).first
            loc.scroll_into_view_if_needed(timeout=2000)
            if loc.is_visible(timeout=2000):
                loc.click(force=True, timeout=3000)
                return True
        except Exception:
            pass

        try:
            return bool(
                page.evaluate(
                    """(pat) => {
                        const re = new RegExp(pat, 'i');
                        const els = Array.from(document.querySelectorAll('button, [role="tab"], [role="radio"], label, div, span'));
                        for (const el of els) {
                            if (el.offsetParent === null || el.children.length > 2) continue;
                            const txt = (el.innerText || el.textContent || '').replace(/\\s+/g, ' ').trim();
                            if (re.test(txt)) {
                                el.scrollIntoView({block: 'center'});
                                el.click();
                                return true;
                            }
                        }
                        return false;
                    }""",
                    pattern_str,
                )
            )
        except Exception:
            return False

    switched = False
    for attempt in range(3):
        _click_by_regex(r"^\s*курьер\s+забер[её]т\s+по\s+адресу\s*$")
        page.wait_for_timeout(500)
        _click_by_regex(r"^\s*в\s+пвз\s*$")
        page.wait_for_timeout(1500)

        try:
            has_door_sklad = page.evaluate(
                """() => ((document.body && document.body.innerText) || '').toLowerCase().includes('дверь-склад')"""
            )
            if has_door_sklad:
                switched = True
                log("-> Режим «Курьер заберёт по адресу -> В ПВЗ» подтверждён (дверь-склад).")
                break
        except Exception:
            pass
        log(f"-> Повторно переключаю «Курьер заберёт по адресу -> В ПВЗ» (попытка {attempt + 2})...")

    if not switched:
        log("[ВНИМАНИЕ] Не удалось подтвердить переключение на «дверь-склад».")

    target_tariff = (tariff_name or "Экспресс дверь-склад").strip()
    if not _safe_click_text(page, target_tariff, timeout=4000):
        _safe_click_text(page, "Экспресс дверь-склад", timeout=4000)
    page.wait_for_timeout(1200)


def _fill_declared_value(page: Page, value: str, log: Callable[[str], None]) -> bool:
    """Заполняет 'Дополнительный сбор за объявленную стоимость'."""
    val = str(value or "").strip()
    if not val:
        return False

    try:
        focused = page.evaluate(
            """() => {
                const all = Array.from(document.querySelectorAll('*'));
                const titleEl = all.find(el => {
                    if (el.children.length > 2) return false;
                    const t = (el.innerText || el.textContent || '').replace(/\\s+/g, ' ').trim().toLowerCase();
                    return t.includes('дополнительный сбор за объявленную стоимость');
                });
                if (!titleEl) return false;

                let box = titleEl.parentElement;
                for (let i = 0; i < 6 && box; i++) {
                    const inp = box.querySelector('input:not([type="hidden"]):not([type="checkbox"]):not([type="radio"])');
                    if (inp && inp.offsetParent !== null) {
                        if (inp.disabled) {
                            const cb = box.querySelector('input[type="checkbox"], [role="checkbox"]');
                            if (cb) cb.click();
                        }
                        inp.scrollIntoView({block: 'center'});
                        inp.focus();
                        inp.click();
                        return true;
                    }
                    box = box.parentElement;
                }
                return false;
            }"""
        )
        if focused:
            page.wait_for_timeout(250)
            page.keyboard.press("ControlOrMeta+A")
            page.keyboard.press("Backspace")
            page.keyboard.type(val, delay=35)
            page.keyboard.press("Tab")
            page.wait_for_timeout(400)
            log(f"-> Объявленная стоимость вписана: {val}")
            return True
    except Exception:
        pass

    try:
        xp = "xpath=//*[contains(normalize-space(.), 'объявленная стоимость') and not(descendant::input)][1]/preceding::input[not(@type='hidden') and not(@type='checkbox') and not(@disabled)][1]"
        if _fill_locator(page.locator(xp).first, val, press_tab=True):
            log(f"-> Объявленная стоимость вписана (XPath): {val}")
            return True
    except Exception:
        pass

    log("[ВНИМАНИЕ] Не удалось вписать объявленную стоимость!")
    return False


def _select_pickup_time(page: Page, time_from: str, time_to: str, log: Callable[[str], None]) -> None:
    """
    Находит два поля времени забора напрямую по их реальным селекторам СДЭК:
    input[data-testid*="senderCourierTimepickersArrivalTime"] / input.uikit-input-control[placeholder="--:--"],
    открывает выпадающую сетку кликом по цифрам (мимо крестика) и выбирает нужное время.
    """
    if not time_from and not time_to:
        return

    try:
        page.keyboard.press("Escape")
    except Exception:
        pass
    page.wait_for_timeout(800)

    def _to_min(t_str: str) -> int:
        try:
            h, m = map(int, t_str.strip().split(":"))
            return h * 60 + m
        except Exception:
            return -1

    def _fmt_min(m: int) -> str:
        return f"{m // 60:02d}:{m % 60:02d}"

    def _find_two_time_inputs():
        selectors = [
            "input[data-testid*='senderCourierTimepickersArrivalTime']",
            "input[data-testid*='senderCourierTimepickers'][placeholder='--:--']",
            "input.uikit-input-control[placeholder='--:--']",
        ]
        for sel in selectors:
            loc = page.locator(sel)
            cnt = loc.count()
            vis = []
            for i in range(cnt):
                el = loc.nth(i)
                try:
                    if el.is_visible(timeout=300):
                        vis.append(el)
                        if len(vis) == 2:
                            return vis
                except Exception:
                    continue
        return []

    def _read_val(inp) -> str:
        try:
            return (inp.input_value() or "").strip()
        except Exception:
            return ""

    def _read_popup_options(inp_box: dict) -> list[dict]:
        """Считывает все доступные ячейки времени ЧЧ:ММ из открывшейся сетки (сверху или снизу от поля)."""
        try:
            return page.evaluate(
                """({cx, cy}) => {
                    const isVis = (el) => {
                        const s = window.getComputedStyle(el);
                        if (s.display === 'none' || s.visibility === 'hidden' || parseFloat(s.opacity) === 0) return false;
                        if (s.pointerEvents === 'none') return false;
                        const r = el.getBoundingClientRect();
                        return r.width >= 15 && r.height >= 12;
                    };
                    const all = Array.from(document.querySelectorAll('div, span, li, button, td, a, p'));
                    const opts = [];
                    for (const el of all) {
                        if (el.tagName === 'INPUT' || !isVis(el)) continue;
                        const txt = (el.innerText || el.textContent || '').trim();
                        if (!/^\\d{2}:\\d{2}$/.test(txt)) continue;
                        const hasChild = Array.from(el.children).some(
                            c => (c.innerText || c.textContent || '').trim() === txt
                        );
                        if (hasChild) continue;
                        const cls = (el.className || '').toString().toLowerCase();
                        if (el.disabled || cls.includes('disabled') || cls.includes('inactive')) continue;
                        const r = el.getBoundingClientRect();
                        const ox = r.left + r.width / 2;
                        const oy = r.top + r.height / 2;
                        if (Math.abs(ox - cx) > 450 || Math.abs(oy - cy) > 450) continue;
                        opts.push({val: txt, x: ox, y: oy});
                    }
                    const byVal = new Map();
                    for (const o of opts) byVal.set(o.val, o);
                    return Array.from(byVal.values());
                }""",
                {"cx": inp_box["x"] + inp_box["width"] / 2, "cy": inp_box["y"] + inp_box["height"] / 2},
            ) or []
        except Exception:
            return []

    def _open_and_pick(inp, desired_time: str) -> str | None:
        if not desired_time:
            return desired_time
        if _read_val(inp) == desired_time:
            return desired_time

        try:
            inp.evaluate("el => el.scrollIntoView({block: 'center'})")
            page.wait_for_timeout(200)
            box = inp.bounding_box()
        except Exception:
            return None

        if not box:
            return None

        inp.click(position={"x": min(22, box["width"] * 0.25), "y": box["height"] / 2}, timeout=2500)
        page.wait_for_timeout(550)
        opts = _read_popup_options(box)

        if len(opts) < 2:
            page.mouse.click(box["x"] + box["width"] + 16, box["y"] + box["height"] / 2)
            page.wait_for_timeout(550)
            opts = _read_popup_options(box)

        if opts:
            desired_m = _to_min(desired_time)
            chosen = next((o for o in opts if o["val"] == desired_time), None)
            if chosen is None and desired_m >= 0:
                opts_sorted = sorted(opts, key=lambda o: _to_min(o["val"]))
                chosen = next((o for o in opts_sorted if _to_min(o["val"]) >= desired_m), opts_sorted[-1])
                log(
                    f"-> В сетке нет {desired_time} (доступно: {opts_sorted[0]['val']}..{opts_sorted[-1]['val']}), "
                    f"выбираю {chosen['val']}"
                )

            if chosen:
                page.mouse.click(chosen["x"], chosen["y"])
                page.wait_for_timeout(500)
                if _read_val(inp) == chosen["val"]:
                    return chosen["val"]

        try:
            inp.click(position={"x": min(22, box["width"] * 0.25), "y": box["height"] / 2}, timeout=2000)
            page.wait_for_timeout(150)
            page.keyboard.press("ControlOrMeta+A")
            page.keyboard.press("Backspace")
            page.keyboard.type(desired_time.replace(":", ""), delay=45)
            page.keyboard.press("Enter")
            page.wait_for_timeout(400)
            if _read_val(inp) == desired_time:
                return desired_time
        except Exception:
            pass

        return None

    for attempt in range(3):
        inps = _find_two_time_inputs()
        if len(inps) < 2:
            log(f"-> Попытка {attempt + 1}: поля времени (uikit-input-control) не найдены, жду...")
            page.wait_for_timeout(800)
            continue

        inp_from, inp_to = inps[0], inps[1]
        cur_from = _read_val(inp_from)
        cur_to = _read_val(inp_to)
        if attempt == 0:
            log(f"-> Найдены поля времени СДЭК: {cur_from or '?'} - {cur_to or '?'}")

        if cur_from == time_from and cur_to == time_to:
            log(f"-> Время забора подтверждено: {cur_from} - {cur_to}")
            return

        if _to_min(time_to) > _to_min(cur_to) >= 0:
            _open_and_pick(inp_to, time_to)
            page.wait_for_timeout(350)
            _open_and_pick(inp_from, time_from)
        else:
            picked_from = _open_and_pick(inp_from, time_from)
            page.wait_for_timeout(350)
            if picked_from and _to_min(picked_from) > _to_min(time_from):
                time_from = picked_from
                time_to = _fmt_min(_to_min(picked_from) + 180)
            _open_and_pick(inp_to, time_to)

        v1 = _read_val(inp_from)
        v2 = _read_val(inp_to)
        if v1 == time_from and v2 == time_to:
            log(f"-> Время забора установлено и подтверждено: {v1} - {v2}")
            return

        log(f"-> Попытка {attempt + 1}: сейчас в полях {v1 or '?'} - {v2 or '?'}, нужно {time_from} - {time_to}...")
        page.keyboard.press("Escape")
        page.wait_for_timeout(450)

    inps_end = _find_two_time_inputs()
    v1 = _read_val(inps_end[0]) if len(inps_end) > 0 else "?"
    v2 = _read_val(inps_end[1]) if len(inps_end) > 1 else "?"
    log(f"[ВНИМАНИЕ] Итоговое время в СДЭК: {v1} - {v2} (ожидалось {time_from} - {time_to})")


def _select_pvz_on_cdek(page: Page, pvz_code: str, pvz_address: str, log: Callable[[str], None]) -> bool:
    """
    Открывает поиск ПВЗ, вводит адрес или точный код и выбирает строго нужный пункт:
    код проверяется с границами слова (чтобы TLT8 никогда не выбрал TLT81 или TLT87),
    с приоритетом на совпадение и кода, и адреса.
    """
    code = (pvz_code or "").strip()
    addr = (pvz_address or "").strip()
    if not code and not addr:
        return False

    short_addr = re.sub(
        r"^(ул\.?|улица|пр-т\.?|проспект|б-р\.?|бульвар|ш\.?|шоссе)\s*",
        "",
        addr,
        flags=re.IGNORECASE,
    ).strip()

    addr_tokens = [
        tok
        for tok in re.sub(r"[^a-zа-я0-9]+", " ", short_addr.lower().replace("ё", "е")).split()
        if tok and tok not in {"ул", "улица", "д", "дом", "пр", "проспект", "корп", "к", "стр", "пом", "оф"}
    ]

    log(f"11. Выбираю ПВЗ: {code or short_addr} ({addr})...")

    search_selectors = [
        "input[placeholder*='Поиск по ПВЗ' i]",
        "input[placeholder*='постамат' i]",
        "input[placeholder*='пункт' i]",
        "input[placeholder*='Поиск' i]",
        "input[placeholder*='адрес' i]",
        "input[placeholder*='улиц' i]",
        "[role='dialog'] input[type='text']",
        ".modal input[type='text']",
    ]

    def _find_visible_search_input():
        for sel in search_selectors:
            try:
                inp = page.locator(sel).last
                if inp.is_visible(timeout=500):
                    return inp
            except Exception:
                continue
        return None

    pvz_inp = _find_visible_search_input()
    if pvz_inp is None:
        for sel in (
            "xpath=//*[contains(normalize-space(.), 'Доставить в ПВЗ')][last()]/following::*[normalize-space(.)='ИЗМЕНИТЬ' or normalize-space(.)='Изменить' or normalize-space(.)='ВЫБРАТЬ ПВЗ' or normalize-space(.)='Выбрать'][1]",
            "button:has-text('ИЗМЕНИТЬ')",
            "text=ИЗМЕНИТЬ",
        ):
            try:
                btn = page.locator(sel).first
                btn.scroll_into_view_if_needed(timeout=2000)
                if btn.is_visible(timeout=1500):
                    btn.click(force=True, timeout=3000)
                    page.wait_for_timeout(1500)
                    break
            except Exception:
                continue
        pvz_inp = _find_visible_search_input()

    if pvz_inp is None:
        log("[ВНИМАНИЕ] Поле поиска ПВЗ в СДЭК не найдено.")
        return False

    def _try_search_and_pick(query_str: str) -> bool:
        try:
            pvz_inp.scroll_into_view_if_needed(timeout=2000)
            pvz_inp.click()
            pvz_inp.press("ControlOrMeta+A")
            pvz_inp.press("Backspace")
            pvz_inp.type(query_str, delay=40)
        except Exception as e:
            log(f"[ВНИМАНИЕ] Ошибка ввода в поиск ПВЗ: {e}")
            return False

        page.wait_for_timeout(1800)

        try:
            picked = page.evaluate(
                """({code, addrTokens}) => {
                    const norm = (s) => (s || '').toLowerCase().replace(/ё/g, 'е').replace(/\\s+/g, ' ').trim();
                    const esc = (s) => s.replace(/[.*+?^${}()|[\\]\\\\]/g, '\\\\$&');
                    const codeRe = code ? new RegExp('(^|[^a-zа-я0-9])' + esc(norm(code)) + '([^a-zа-я0-9]|$)', 'i') : null;

                    const els = Array.from(document.querySelectorAll(
                        'li, [role="option"], [class*="pvz" i], [class*="office" i], [class*="item" i], [class*="point" i], div, span'
                    ));

                    let bestEl = null;
                    let bestScore = -1;

                    for (let i = els.length - 1; i >= 0; i--) {
                        const el = els[i];
                        if (el.offsetParent === null || el.tagName === 'INPUT') continue;
                        if (el.children.length > 5) continue;
                        const rawTxt = (el.innerText || el.textContent || '').trim();
                        if (!rawTxt || rawTxt.length > 240) continue;
                        const txt = norm(rawTxt);

                        const hasExactCode = codeRe ? codeRe.test(txt) : false;
                        let addrHits = 0;
                        for (const tok of addrTokens) {
                            if (txt.includes(tok)) addrHits++;
                        }
                        const hasAllAddr = addrTokens.length > 0 && addrHits === addrTokens.length;

                        let score = 0;
                        if (hasExactCode && hasAllAddr) score = 100;
                        else if (hasExactCode && addrHits > 0) score = 90 + addrHits;
                        else if (hasExactCode) score = 80;
                        else if (hasAllAddr) score = 70;
                        else if (addrTokens.length >= 2 && addrHits >= addrTokens.length - 1) score = 50 + addrHits;

                        if (score > bestScore) {
                            bestScore = score;
                            bestEl = el;
                        }
                    }

                    if (bestEl && bestScore >= 50) {
                        bestEl.scrollIntoView({block: 'center'});
                        bestEl.click();
                        return true;
                    }
                    return false;
                }""",
                {"code": code, "addrTokens": addr_tokens},
            )
            return bool(picked)
        except Exception:
            return False

    queries = []
    if short_addr:
        queries.append(short_addr)
    if code and code not in queries:
        queries.append(code)

    picked_item = False
    for q in queries:
        if _try_search_and_pick(q):
            picked_item = True
            break

    page.wait_for_timeout(1000)

    for btn_text in ("ВЫБРАТЬ", "Выбрать", "Выбрать пункт"):
        try:
            btn = page.get_by_role("button", name=btn_text, exact=False).last
            if btn.is_visible(timeout=1200):
                btn.click(force=True, timeout=2500)
                page.wait_for_timeout(800)
                log(f"-> ПВЗ выбран: {code or short_addr} ({addr})")
                return True
        except Exception:
            pass

    if picked_item:
        log(f"-> ПВЗ выбран из списка: {code or short_addr} ({addr})")
        return True

    log(f"[ВНИМАНИЕ] Не удалось выбрать ПВЗ «{code or short_addr}».")
    return False


def _fill_order_comment(page: Page, comment: str, log: Callable[[str], None]) -> bool:
    """Надёжно заполняет textarea в блоке 'Комментарий к заказу' (например, 'УПД')."""
    text = (comment or "").strip()
    if not text:
        return False

    try:
        focused = page.evaluate(
            """() => {
                const all = Array.from(document.querySelectorAll('h1, h2, h3, h4, div, label, span'));
                const titleEl = all.find(el => {
                    if (el.children.length > 1) return false;
                    const t = (el.innerText || el.textContent || '').trim().toLowerCase();
                    return t === 'комментарий к заказу';
                });
                if (titleEl) {
                    let box = titleEl.parentElement;
                    for (let i = 0; i < 4 && box; i++) {
                        const ta = box.querySelector('textarea:not([disabled])');
                        if (ta && ta.offsetParent !== null) {
                            ta.scrollIntoView({block: 'center'});
                            ta.focus();
                            ta.click();
                            return true;
                        }
                        box = box.parentElement;
                    }
                }
                const tas = Array.from(document.querySelectorAll('textarea:not([disabled])')).filter(el => el.offsetParent !== null);
                if (tas.length > 0) {
                    const lastTa = tas[tas.length - 1];
                    lastTa.scrollIntoView({block: 'center'});
                    lastTa.focus();
                    lastTa.click();
                    return true;
                }
                return false;
            }"""
        )
        if focused:
            page.wait_for_timeout(200)
            page.keyboard.press("ControlOrMeta+A")
            page.keyboard.press("Backspace")
            page.keyboard.type(text, delay=35)
            page.keyboard.press("Tab")
            page.wait_for_timeout(400)
            log(f"-> Комментарий к заказу вписан: {text}")
            return True
    except Exception:
        pass

    try:
        ta = page.locator("textarea").last
        if _fill_locator(ta, text, press_tab=True):
            log(f"-> Комментарий к заказу вписан (textarea): {text}")
            return True
    except Exception:
        pass

    log("[ВНИМАНИЕ] Не удалось вписать комментарий к заказу!")
    return False


def _download_waybill_from_order_list(
    page: Page,
    context,
    copies: int,
    log: Callable[[str], None],
    known_tracks: set[str],
    order: dict,
    expected_track: str = "",
    slot_id: int = 1,
) -> tuple[str | None, str]:
    """
    Переходит в Список заказов -> находит СТРОГО НОВЫЙ заказ ЭТОГО получателя:
    1) НИКОГДА не хватает старые треки (history.json / preexisting / _CLAIMED_TRACKS);
    2) Перехватывает JSON-данные списка заказов и сверяет получателя/телефон/ПВЗ —
       если трек принадлежит чужому клиенту, НАМЕРТВО блокирует его;
    3) Нет никакого отката на первую строку — если нового заказа нет, отменяет печать.
    """
    log("14. Перехожу в «Список заказов» для печати накладной (3 копии)...")
    city_to = order.get("city_to", "")
    city_short = re.sub(r"\s+", " ", (city_to or "").split(",")[0].lower().replace("ё", "е")).strip()

    order_meta_map: dict[str, str] = {}

    def on_list_response(response):
        try:
            url = (response.url or "").lower()
            if "cdek.ru" not in url:
                return
            ct = (response.headers.get("content-type") or "").lower()
            if "json" not in ct or response.status != 200:
                return
            if not any(k in url for k in ("order", "history", "list", "search", "waybill", "graphql")):
                return
            body = response.json()
            _collect_order_meta_from_json(body, order_meta_map)
        except Exception:
            pass

    clicked_dots = False
    track_number = ""

    page.on("response", on_list_response)
    try:
        for attempt in range(1, 4):
            try:
                page.goto("https://lk.cdek.ru/order-history", wait_until="domcontentloaded", timeout=30000)
            except Exception:
                _safe_click_text(page, "Список заказов", timeout=4000)

            page.wait_for_timeout(2500)
            _dismiss_popups_once(page, log)

            try:
                page.wait_for_selector("text=Создан", timeout=12000)
            except Exception:
                pass
            page.wait_for_timeout(1200)

            with _TRACK_LOCK:
                now_ts = time.time()
                expired = [k for k, ts in _CLAIMED_TRACKS.items() if now_ts - ts > 86400]
                for k in expired:
                    _CLAIMED_TRACKS.pop(k, None)

                with _HISTORY_LOCK:
                    disk_tracks = _load_history_tracks_unlocked()

                blocked = set(known_tracks) | disk_tracks | set(_CLAIMED_TRACKS.keys())
                if expected_track:
                    blocked.discard(expected_track)

                # Отсекаем треки, которые по JSON API СДЭК точно принадлежат ДРУГОМУ получателю
                mismatched_tracks: set[str] = set()
                for tr_k, meta_txt in list(order_meta_map.items()):
                    if tr_k in blocked:
                        continue
                    if not _meta_matches_order(meta_txt, order):
                        mismatched_tracks.add(tr_k)
                if mismatched_tracks:
                    blocked |= mismatched_tracks

                try:
                    res = page.evaluate(
                        """({cityShort, blockedTracks, expectedTrack}) => {
                            const norm = (s) => (s || '').toLowerCase().replace(/ё/g, 'е').replace(/\\s+/g, ' ').trim();
                            const blocked = new Set(blockedTracks || []);
                            const rows = Array.from(document.querySelectorAll('tbody tr, [class*="order-row" i], [class*="table-row" i]'))
                                .filter(r => r.offsetParent !== null && /\\d{9,}/.test(r.innerText || ''));
                            if (rows.length === 0) return {clicked: false, track: '', found: false};

                            const parsed = rows.slice(0, 20).map((row, idx) => {
                                const raw = row.innerText || '';
                                const low = norm(raw);
                                const m = raw.match(/\\b(\\d{9,12})\\b/);
                                const track = m ? m[1] : '';
                                const isCreated = low.includes('создан');
                                const hasCity = cityShort ? low.includes(cityShort) : false;
                                const isNew = Boolean(track) && !blocked.has(track);
                                return {row, track, isCreated, hasCity, isNew, idx};
                            });

                            let target = null;
                            if (expectedTrack) {
                                target = parsed.find(r => r.track === expectedTrack && r.isNew) || null;
                            } else {
                                target =
                                    parsed.find(r => r.isNew && r.isCreated && r.hasCity) ||
                                    parsed.find(r => r.isNew && r.isCreated) ||
                                    parsed.find(r => r.isNew && r.hasCity) ||
                                    parsed.find(r => r.isNew) ||
                                    null;
                            }

                            if (!target) {
                                return {clicked: false, track: '', found: false};
                            }

                            const row = target.row;
                            const track = target.track;
                            const btns = Array.from(row.querySelectorAll('button, [role="button"], svg, [class*="menu" i], [class*="more" i], [class*="dots" i]'))
                                .filter(el => el.offsetParent !== null);
                            if (btns.length > 0) {
                                let rightmost = btns[0];
                                let maxRight = rightmost.getBoundingClientRect().right;
                                for (const b of btns) {
                                    const r = b.getBoundingClientRect().right;
                                    if (r >= maxRight) {
                                        maxRight = r;
                                        rightmost = b;
                                    }
                                }
                                rightmost.scrollIntoView({block: 'center'});
                                rightmost.click();
                                return {clicked: true, track: track, found: true};
                            }
                            return {clicked: false, track: track, found: true};
                        }""",
                        {
                            "cityShort": city_short,
                            "blockedTracks": list(blocked),
                            "expectedTrack": expected_track,
                        },
                    )
                    if isinstance(res, dict) and res.get("found"):
                        clicked_dots = bool(res.get("clicked"))
                        track_number = str(res.get("track") or "").strip()
                        if track_number:
                            _CLAIMED_TRACKS[track_number] = time.time()
                        break
                except Exception:
                    pass

            if attempt < 3:
                log(f"-> Новый заказ ещё не появился в списке (попытка {attempt}/3), обновляю страницу...")
                page.wait_for_timeout(2000)
    finally:
        try:
            page.remove_listener("response", on_list_response)
        except Exception:
            pass

    if not track_number:
        log("[ОШИБКА] Новый заказ не появился в «Списке заказов» СДЭК! Печать ЗАПРЕЩЕНА — чужую накладную не печатаю.")
        return None, ""

    log(f"-> Найден и проверен новый трек-номер заказа: {track_number}")

    if not clicked_dots:
        log("[ОШИБКА] Не удалось нажать три точки у нового заказа — печать не выполнена.")
        return None, track_number

    page.wait_for_timeout(800)

    log("-> Выбираю «Распечатать документы»...")
    if not _safe_click_text(page, "Распечатать документы", timeout=4000):
        log("[ОШИБКА] Пункт «Распечатать документы» не найден — накладная не распечатана.")
        return None, track_number

    page.wait_for_timeout(1200)

    log(f"-> Выставляю «Накладная» — количество копий: {copies}...")
    _safe_click_text(page, "Накладная", timeout=2000)
    page.wait_for_timeout(300)

    if not _fill_after_label(page, "Количество копий", str(copies), press_tab=True):
        try:
            inp = page.locator("input[type='number'], [role='dialog'] input, .modal input").first
            _fill_locator(inp, str(copies), press_tab=True)
        except Exception:
            pass

    page.wait_for_timeout(400)

    log("-> Нажимаю «РАСПЕЧАТАТЬ» и перехватываю PDF...")
    pdf_url = None
    new_page = None
    try:
        with context.expect_page(timeout=25000) as new_page_info:
            if not _safe_click_text(page, "РАСПЕЧАТАТЬ", timeout=4000, exact=True):
                _safe_click_text(page, "Распечатать", timeout=4000)
        new_page = new_page_info.value
        new_page.wait_for_load_state("domcontentloaded", timeout=20000)
        page.wait_for_timeout(1000)
        pdf_url = new_page.url
    except Exception as e:
        log(f"[ОШИБКА] Новая вкладка с PDF не открылась: {e}")
        return None, track_number

    if not pdf_url:
        return None, track_number

    try:
        resp = context.request.get(pdf_url, timeout=30000)
        if resp.ok:
            body = resp.body()
            filename = f"cdek_waybill_{track_number}_{int(time.time())}_w{slot_id}.pdf"
            pdf_path = os.path.join(DOWNLOADS_DIR, filename)
            with open(pdf_path, "wb") as f:
                f.write(body)
            log(f"-> PDF накладной ({copies} коп.) сохранён: {filename}")
            try:
                if new_page:
                    new_page.close()
            except Exception:
                pass
            return pdf_path, track_number
        else:
            log(f"[ОШИБКА] Не удалось скачать PDF (код {resp.status}).")
    except Exception as e:
        log(f"[ОШИБКА] Ошибка скачивания PDF: {e}")

    return None, track_number


def _fill_phone_in_section(page: Page, section_title: str, phone: str) -> bool:
    """
    Аккуратно заполняет телефон с учётом маски +7 в СДЭК:
    предварительно закрывает выпадающую подсказку автозаполнения ФИО и проверяет, что номер реально вписался.
    """
    if not phone:
        return False
    digits = re.sub(r"\D", "", phone)
    if len(digits) == 11 and digits[0] in ("7", "8"):
        formatted = f"+7{digits[1:]}"
        short10 = digits[1:]
    elif len(digits) == 10:
        formatted = f"+7{digits}"
        short10 = digits
    else:
        formatted = phone
        short10 = phone

    tail4 = digits[-4:] if len(digits) >= 4 else digits

    for attempt in range(2):
        _close_autocomplete(page)
        for pref in _section_prefix(section_title):
            xp = f"xpath={pref}/following::*[contains(text(), 'Телефон')][1]/following::input[not(@type='hidden') and not(@disabled)][1]"
            loc = page.locator(xp).first
            try:
                loc.scroll_into_view_if_needed(timeout=2000)
                if not loc.is_visible(timeout=1500):
                    continue
                if attempt == 0:
                    loc.click(timeout=2000)
                else:
                    loc.evaluate("el => { el.focus(); el.click(); }")
                page.wait_for_timeout(150)
                loc.press("ControlOrMeta+A")
                loc.press("Backspace")
                current = (loc.input_value() or "").strip()
                if current.startswith("+7"):
                    loc.type(short10, delay=30)
                else:
                    loc.fill(formatted)
                page.wait_for_timeout(200)
                after_digits = re.sub(r"\D", "", loc.input_value() or "")
                if not tail4 or after_digits.endswith(tail4):
                    return True
            except Exception:
                continue
    return False


def _click_in_section(page: Page, section_title: str, button_text: str, timeout: int = 2500) -> bool:
    if not button_text:
        return False
    for pref in _section_prefix(section_title):
        xp = f"xpath={pref}/following::*[contains(normalize-space(.), '{button_text}') and not(descendant::*[contains(normalize-space(.), '{button_text}')])][1]"
        try:
            loc = page.locator(xp).first
            loc.scroll_into_view_if_needed(timeout=1500)
            loc.click(timeout=timeout)
            return True
        except Exception:
            continue
    return False


def _safe_click_text(page: Page, text: str, timeout: int = 2500, exact: bool = False) -> bool:
    if not text:
        return False
    try:
        loc = page.get_by_text(text, exact=exact).first
        loc.scroll_into_view_if_needed(timeout=1500)
        loc.click(timeout=timeout)
        return True
    except Exception:
        return False


def _dismiss_popups_once(page: Page, log: Callable[[str], None]) -> bool:
    """Одна быстрая попытка закрыть всплывающее окно 'ХОРОШО'."""
    pattern = re.compile(r"^\s*(хорошо|понятно|закрыть)\s*$", re.IGNORECASE)

    for frame in page.frames:
        try:
            btn = frame.get_by_role("button", name=pattern).first
            if btn.is_visible(timeout=250):
                log("-> Нажимаю «ХОРОШО» во всплывающем окне...")
                btn.click(force=True, timeout=2000)
                page.wait_for_timeout(500)
                return True
        except Exception:
            pass

        try:
            loc = frame.get_by_text(pattern).first
            if loc.is_visible(timeout=250):
                log("-> Нажимаю «ХОРОШО» во всплывающем окне...")
                loc.click(force=True, timeout=2000)
                page.wait_for_timeout(500)
                return True
        except Exception:
            pass

    try:
        clicked_js = page.evaluate(
            """() => {
                const targets = Array.from(document.querySelectorAll('button, a, div, span'));
                for (const el of targets) {
                    const txt = (el.innerText || el.textContent || '').trim().toLowerCase();
                    if (txt === 'хорошо' && el.offsetParent !== null) {
                        el.click();
                        return 'хорошо';
                    }
                }
                const modalText = (document.body && document.body.innerText) || '';
                if (modalText.toLowerCase().includes('войти по номеру телефона')) {
                    const closeBtn = document.querySelector('[class*="close" i], [aria-label*="close" i], [aria-label*="закрыть" i]');
                    if (closeBtn) {
                        closeBtn.click();
                        return 'close';
                    }
                }
                return null;
            }"""
        )
        if clicked_js:
            log(f"-> Закрыл всплывающее окно ({clicked_js})...")
            page.wait_for_timeout(500)
            return True
    except Exception:
        pass

    return False


def _is_cabinet_loaded(page: Page) -> bool:
    """Проверяет, что мы уже внутри личного кабинета СДЭК (не на странице авторизации/SSO)."""
    url = (page.url or "").lower()
    if any(tok in url for tok in ("openid-connect", "keycloak", "/auth", "login", "sso")):
        return False
    if "order-history" in url or (
        "lk.cdek.ru" in url and url.rstrip("/") != "https://lk.cdek.ru"
    ):
        return True
    try:
        return bool(
            page.evaluate(
                """() => {
                    const t = (document.body && document.body.innerText) || '';
                    return t.includes('Список заказов') || t.includes('Новый заказ');
                }"""
            )
        )
    except Exception:
        return False


def _wait_for_cabinet_loaded(page: Page, log: Callable[[str], None], timeout_sec: int = 180) -> bool:
    """Ждёт входа в личный кабинет по URL или содержимому и сразу закрывает модалку 'ХОРОШО'."""
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        if _is_cabinet_loaded(page):
            _dismiss_popups_once(page, log)
            return True

        if _dismiss_popups_once(page, log):
            if _is_cabinet_loaded(page):
                return True

        page.wait_for_timeout(500)
    return False


def _click_login_submit(page: Page) -> None:
    """Нажимает кнопку «Войти» на форме авторизации."""
    for pattern in (r"^\s*войти\s*$", r"войти"):
        try:
            btn = page.get_by_role("button", name=re.compile(pattern, re.IGNORECASE)).first
            if btn.is_visible(timeout=800):
                btn.click(force=True, timeout=3000)
                return
        except Exception:
            pass
    if not _safe_click_text(page, "Войти", timeout=2000, exact=False):
        page.keyboard.press("Enter")


def _perform_login(page: Page, login: str, password: str, log: Callable[[str], None]) -> None:
    """
    Переключает новую форму входа СДЭК на вкладку «Email/Логин»,
    вводит логин/пароль и АВТОМАТИЧЕСКИ распознаёт и вводит капчу с картинки (до 6 попыток).
    """
    ocr = _get_captcha_ocr(log)
    max_attempts = 6
    last_code = ""

    for attempt in range(1, max_attempts + 1):
        if _is_cabinet_loaded(page):
            return

        try:
            tab = page.get_by_text(re.compile(r"email\s*/\s*логин", re.IGNORECASE)).first
            if tab.is_visible(timeout=1500):
                if attempt == 1:
                    log("-> Переключаю вход на вкладку «Email/Логин»...")
                tab.click(force=True, timeout=3000)
                page.wait_for_timeout(600)
        except Exception:
            pass

        login_selectors = [
            "input[name='username']",
            "input[name='login']",
            "input[type='email']",
            "input[placeholder*='Email' i]",
            "input[placeholder*='Логин' i]",
            "input[type='text']:not([placeholder*='картинк' i]):not([name*='captcha' i])",
        ]
        for sel in login_selectors:
            if _fill_locator(page.locator(sel).first, login):
                break

        _fill_locator(page.locator("input[type='password'], input[name='password']").first, password)
        page.wait_for_timeout(250)

        try:
            rem = page.locator("input[type='checkbox']").first
            if rem.is_visible(timeout=400) and not rem.is_checked():
                rem.check(force=True)
        except Exception:
            pass

        captcha_loc = page.locator(
            "input[placeholder*='картинк' i], input[placeholder*='код с' i], input[name*='captcha' i], input[id*='captcha' i]"
        ).first
        has_captcha = False
        try:
            has_captcha = captcha_loc.is_visible(timeout=800)
        except Exception:
            has_captcha = False

        if not has_captcha:
            log("-> Капчи нет, нажимаю «Войти»...")
            _click_login_submit(page)
            page.wait_for_timeout(2500)
            if _is_cabinet_loaded(page):
                return
            continue

        if ocr is None:
            try:
                captcha_loc.click(timeout=1500)
            except Exception:
                pass
            log("-> Модуль автокапчи недоступен — введи капчу вручную в браузере.")
            return

        img_bytes, img_box = _capture_captcha_png(page, captcha_loc, log)
        if not img_bytes:
            log(f"-> Попытка {attempt}: область капчи не найдена, жду...")
            page.wait_for_timeout(1000)
            continue

        try:
            with _OCR_LOCK:
                raw_code = str(ocr.classification(img_bytes) or "").strip()
            code = re.sub(r"[^a-zA-Z0-9]", "", raw_code)
        except Exception as e:
            log(f"-> Ошибка чтения капчи (попытка {attempt}): {e}")
            code = ""

        if len(code) < 3 or code == last_code:
            log(f"-> Попытка {attempt}: обновляю капчу («{raw_code}»)...")
            _click_captcha_refresh(page, img_box)
            page.wait_for_timeout(1200)
            continue

        last_code = code
        log(f"-> Автокапча (попытка {attempt}/{max_attempts}): распознано «{code}», вхожу...")
        _fill_locator(captcha_loc, code)
        page.wait_for_timeout(250)
        _click_login_submit(page)

        for _ in range(8):
            page.wait_for_timeout(500)
            if _is_cabinet_loaded(page):
                log("-> Капча пройдена автоматически!")
                return

        log(f"-> Попытка {attempt} не подошла, пробую следующую капчу...")
        page.wait_for_timeout(800)

    log("-> Автокапча исчерпала попытки — введи код с картинки вручную в браузере.")


def _extract_region_stems(city_value: str) -> list[str]:
    """Из 'Радужный, Владимирская область' вытаскивает основу региона ['владимир'] для точного выбора из списка."""
    parts = [p.strip() for p in (city_value or "").split(",") if p.strip()]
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


def _fill_city_field(
    page: Page,
    field_label: str,
    city_value: str,
    use_moscow_quicklink: bool = False,
    log: Callable[[str], None] | None = None,
) -> bool:
    """
    Заполняет поле города отправителя или получателя и выбирает из выпадающего списка
    строго отдельную строку (а не общий контейнер списка), с учётом области/региона
    и проверкой, что значение действительно подставилось в поле.
    """
    if not city_value:
        return False

    if use_moscow_quicklink and "москва" in city_value.lower():
        try:
            quick = page.locator(
                f"xpath=//*[contains(text(), '{field_label}')]/following::*[normalize-space(text())='Москва'][1]"
            ).first
            if quick.is_visible(timeout=2000):
                quick.click()
                page.wait_for_timeout(700)
                inp = page.locator(
                    f"xpath=//*[contains(text(), '{field_label}')]/following::input[not(@type='hidden') and not(@disabled)][1]"
                ).first
                if "москва" in (inp.input_value() or "").lower():
                    return True
        except Exception:
            pass

    inp = page.locator(
        f"xpath=//*[contains(text(), '{field_label}')]/following::input[not(@type='hidden') and not(@disabled)][1]"
    ).first

    parts = [p.strip() for p in city_value.split(",") if p.strip()]
    city_short = parts[0] if parts else city_value.strip()
    city_norm = re.sub(r"\s+", " ", city_short.lower().replace("ё", "е")).strip()
    region_stems = _extract_region_stems(city_value)
    region_raw = parts[1] if len(parts) > 1 else ""

    def _is_selected(chosen_text: str = "") -> str | None:
        try:
            cur_val = (inp.input_value() or "").strip()
        except Exception:
            return None
        cv = re.sub(r"\s+", " ", cur_val.lower().replace("ё", "е")).strip()
        ct = re.sub(r"\s+", " ", (chosen_text or "").lower().replace("ё", "е")).strip()
        if not cv:
            return None
        if "," in cv and city_norm in cv:
            return cur_val
        if ct and cv == ct and len(cv) > len(city_norm):
            return cur_val
        return None

    def _scan_option(require_region: bool) -> dict:
        try:
            box = inp.bounding_box()
            if not box:
                return {"found": False, "count": 0, "region_matched": False, "text": "", "cx": 0, "cy": 0}
            return page.evaluate(
                """({ix, iy, iw, ih, cityNorm, regionStems, requireRegion}) => {
                    const norm = (s) => (s || '').toLowerCase().replace(/ё/g, 'е').replace(/\\s+/g, ' ').trim();
                    const isVis = (el) => {
                        const s = window.getComputedStyle(el);
                        if (s.display === 'none' || s.visibility === 'hidden' || parseFloat(s.opacity) === 0) return false;
                        const r = el.getBoundingClientRect();
                        return r.width >= 60 && r.height >= 16 && r.height <= 85;
                    };

                    const bannedTags = new Set(['UL', 'OL', 'NAV', 'FORM', 'TABLE', 'TBODY', 'SECTION', 'INPUT', 'TEXTAREA']);
                    const els = Array.from(document.querySelectorAll(
                        'li, [role="option"], [class*="option" i], [class*="item" i], [class*="dropdown" i] div, [class*="list" i] div, [class*="menu" i] div, div, span'
                    ));

                    const candidates = [];
                    for (const el of els) {
                        if (bannedTags.has(el.tagName) || !isVis(el)) continue;
                        if (el.children.length > 4) continue;
                        const r = el.getBoundingClientRect();
                        if (r.top < iy + ih - 10 || r.top > iy + ih + 460) continue;
                        if (Math.abs(r.left - ix) > 220) continue;

                        const raw = (el.innerText || el.textContent || '').trim();
                        if (!raw || raw.length > 160) continue;

                        const lines = raw.split(/\\r?\\n/).map(l => l.trim()).filter(Boolean);
                        if (lines.length > 1) continue;

                        const txt = norm(raw);
                        if (!txt.includes(cityNorm)) continue;

                        const hasBetterDescendant = Array.from(el.querySelectorAll('*')).some(c => {
                            if (!isVis(c)) return false;
                            const ct = norm(c.innerText || c.textContent || '');
                            return ct === txt || (ct.includes(cityNorm) && ct.includes(','));
                        });
                        if (hasBetterDescendant) continue;

                        const hasComma = txt.includes(',');
                        const firstPart = txt.split(',')[0].trim();
                        const exactCity = firstPart === cityNorm;

                        let regHits = 0;
                        for (const st of regionStems) {
                            if (txt.includes(st)) regHits++;
                        }

                        let score = 0;
                        if (exactCity) score += 50;
                        else if (txt.startsWith(cityNorm)) score += 30;
                        if (hasComma) score += 25;
                        if (el.tagName === 'LI' || el.getAttribute('role') === 'option') score += 10;
                        if (regHits > 0) score += 100 * regHits;

                        let depth = 0;
                        let p = el;
                        while (p) { depth++; p = p.parentElement; }

                        candidates.push({el, raw, score, regHits, top: r.top, depth});
                    }

                    if (candidates.length === 0) {
                        return {found: false, count: 0, region_matched: false, text: '', cx: 0, cy: 0};
                    }

                    const byText = new Map();
                    for (const c of candidates) {
                        const prev = byText.get(c.raw);
                        if (!prev || c.score > prev.score || (c.score === prev.score && c.depth > prev.depth)) {
                            byText.set(c.raw, c);
                        }
                    }
                    const uniq = Array.from(byText.values());
                    uniq.sort((a, b) => (b.score - a.score) || (a.top - b.top));
                    const best = uniq[0];

                    if (requireRegion && regionStems.length > 0 && best.regHits === 0) {
                        return {found: false, count: uniq.length, region_matched: false, text: best.raw, cx: 0, cy: 0};
                    }

                    best.el.scrollIntoView({block: 'center'});
                    const r2 = best.el.getBoundingClientRect();
                    return {
                        found: true,
                        count: uniq.length,
                        region_matched: best.regHits > 0,
                        text: best.raw,
                        cx: r2.left + r2.width / 2,
                        cy: r2.top + r2.height / 2,
                    };
                }""",
                {
                    "ix": box["x"],
                    "iy": box["y"],
                    "iw": box["width"],
                    "ih": box["height"],
                    "cityNorm": city_norm,
                    "regionStems": region_stems,
                    "requireRegion": require_region,
                },
            ) or {"found": False, "count": 0, "region_matched": False, "text": "", "cx": 0, "cy": 0}
        except Exception:
            return {"found": False, "count": 0, "region_matched": False, "text": "", "cx": 0, "cy": 0}

    def _pick_and_verify(require_region: bool) -> bool:
        res = _scan_option(require_region=require_region)
        if not res.get("found"):
            return False
        cx, cy = res.get("cx", 0), res.get("cy", 0)
        chosen_text = res.get("text", "")
        if cx > 0 and cy > 0:
            page.mouse.click(cx, cy)
            page.wait_for_timeout(700)
            selected = _is_selected(chosen_text)
            if selected:
                if log:
                    log(f"-> Выбран город: {selected}")
                return True

            page.mouse.move(cx, cy)
            page.mouse.down()
            page.wait_for_timeout(80)
            page.mouse.up()
            page.wait_for_timeout(700)
            selected = _is_selected(chosen_text)
            if selected:
                if log:
                    log(f"-> Выбран город: {selected}")
                return True
        return False

    if not _fill_locator(inp, city_short):
        return False
    page.wait_for_timeout(1500)

    if region_stems:
        if _pick_and_verify(require_region=True):
            return True

        if region_raw:
            combo = f"{city_short}, {region_raw}"
            if _fill_locator(inp, combo):
                page.wait_for_timeout(1500)
                if _pick_and_verify(require_region=True):
                    return True
                if _pick_and_verify(require_region=False):
                    return True

            _fill_locator(inp, city_short)
            page.wait_for_timeout(1400)

    if _pick_and_verify(require_region=False):
        return True

    try:
        inp.click()
        page.wait_for_timeout(250)
    except Exception:
        pass
    page.keyboard.press("ArrowDown")
    page.keyboard.press("Enter")
    page.wait_for_timeout(700)
    selected = _is_selected()
    if log and selected:
        log(f"-> Выбран город: {selected}")
    return True


def run_cdek_order(order: dict, log: Callable[[str], None]) -> None:
    """Создаёт новый заказ в lk.cdek.ru, заполняет все поля и печатает 3 копии накладной через SumatraPDF."""
    login = order.get("login", "").strip()
    password = order.get("password", "").strip()

    slot_id, profile_path = _acquire_profile_slot()

    def wlog(msg: str) -> None:
        log(f"[Окно {slot_id}] {msg}" if slot_id > 1 else msg)

    try:
        pickup_date, time_from, time_to = _resolve_pickup_slot(
            order.get("pickup_date", ""),
            order.get("time_from", "12:00"),
            order.get("time_to", "15:00"),
            wlog,
        )

        offset = ((slot_id - 1) % 5) * 45

        with sync_playwright() as p:
            wlog(f"1. Запускаю браузер (окно #{slot_id}, сохранение сессии включено, геолокация отключена)...")
            launch_args = [
                "--disable-blink-features=AutomationControlled",
                "--disable-infobars",
                "--no-sandbox",
                "--deny-permission-prompts",
                f"--window-position={40 + offset},{30 + offset}",
            ]
            ctx_kwargs = dict(
                user_data_dir=profile_path,
                headless=False,
                slow_mo=80,
                args=launch_args,
                viewport={"width": 1366, "height": 860},
                accept_downloads=True,
                permissions=[],
                user_agent=(
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/124.0.0.0 Safari/537.36"
                ),
            )
            try:
                context = p.chromium.launch_persistent_context(channel="chrome", **ctx_kwargs)
            except Exception:
                context = p.chromium.launch_persistent_context(**ctx_kwargs)

            context.add_init_script(
                "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
            )
            if slot_id > 1:
                _seed_shared_cookies(context)
            page = context.pages[0] if context.pages else context.new_page()

            try:
                # --- ШАГ 1: ВХОД (автопропуск по сессии или автокапча) ---
                wlog("2. Открываю lk.cdek.ru...")
                page.goto(CDEK_URL, wait_until="domcontentloaded", timeout=60000)
                page.wait_for_timeout(2000)

                if _is_cabinet_loaded(page):
                    wlog("-> Сессия активна — вход выполнен автоматически без капчи!")
                    _dismiss_popups_once(page, wlog)
                    _save_shared_cookies(context)
                else:
                    _perform_login(page, login, password, wlog)
                    if not _wait_for_cabinet_loaded(page, wlog, timeout_sec=180):
                        raise RuntimeError("Не удалось дождаться входа в личный кабинет СДЭК.")
                    _save_shared_cookies(context)

                # ЗАМОК 1: Запоминаем ВСЕ старые треки (из history.json + видимые в СДЭК ДО создания заказа)
                known_tracks = _load_known_tracks()
                if "order-history" in (page.url or "").lower():
                    try:
                        page.wait_for_selector("tbody tr", timeout=2500)
                    except Exception:
                        pass
                    known_tracks |= _read_visible_order_tracks(page)

                # --- ШАГ 2: КЛИК «Новый заказ» + автовозврат на старый дизайн ---
                wlog("3. Открываю «Новый заказ»...")
                opened_new_order = False
                for _ in range(5):
                    _dismiss_popups_once(page, wlog)
                    if _ensure_old_design(page, wlog):
                        page.wait_for_timeout(1500)

                    try:
                        if page.get_by_text("О заказе", exact=False).first.is_visible(timeout=500):
                            opened_new_order = True
                            break
                    except Exception:
                        pass

                    clicked = False
                    for selector in (
                        "a:has-text('Новый заказ')",
                        "button:has-text('НОВЫЙ ЗАКАЗ')",
                        "text=Новый заказ",
                        "text=НОВЫЙ ЗАКАЗ",
                    ):
                        try:
                            loc = page.locator(selector).first
                            if loc.is_visible(timeout=1500):
                                loc.click(force=True, timeout=3000)
                                clicked = True
                                break
                        except Exception:
                            continue

                    if clicked:
                        page.wait_for_timeout(1500)
                        _ensure_old_design(page, wlog)
                        try:
                            page.wait_for_selector("text=О заказе", timeout=6000)
                            opened_new_order = True
                            break
                        except Exception:
                            pass
                    page.wait_for_timeout(800)

                if not opened_new_order:
                    _ensure_old_design(page, wlog)
                    page.wait_for_selector("text=О заказе", timeout=25000)

                page.wait_for_timeout(1500)

                # --- ШАГ 3: БЛОК «О ЗАКАЗЕ» ---
                wlog("4. Заполняю блок «О заказе» (Отправитель: Москва -> Город получателя)...")
                _click_in_section(page, "О заказе", order.get("role", "ОТПРАВИТЕЛЕМ"))
                _click_in_section(page, "О заказе", order.get("payer", "ПО ДОГОВОРУ"))
                page.wait_for_timeout(400)

                _fill_city_field(page, "Город отправителя", "Москва", use_moscow_quicklink=True, log=wlog)
                if order.get("city_to"):
                    _fill_city_field(page, "Город получателя", order["city_to"], use_moscow_quicklink=False, log=wlog)

                # --- ШАГ 4: БЛОК «ОТПРАВИТЕЛЬ» ---
                wlog("5. Заполняю контактное лицо отправителя (Крылова)...")
                _fill_after_label(page, "ФИО", order.get("sender_fio", "Крылова Людмила Борисовна"), section_title="Отправитель")
                _close_autocomplete(page)
                _fill_phone_in_section(page, "Отправитель", order.get("sender_phone", "+7 916 195 36 94"))

                # --- ШАГ 5: БЛОК «ПОЛУЧАТЕЛЬ» ---
                wlog("6. Заполняю блок «Получатель»...")
                rec_type = order.get("recipient_type", "ФИЗ. ЛИЦО")
                _click_in_section(page, "Получатель", rec_type)
                page.wait_for_timeout(500)

                rec_company = (order.get("recipient_company") or "").strip()
                rec_fio = (order.get("recipient_fio") or "").strip()

                if rec_type == "ЮР. ЛИЦО":
                    company_val = rec_company or rec_fio
                    fio_val = rec_fio or rec_company
                    _fill_after_label(page, "Наименование", company_val, section_title="Получатель")
                    _close_autocomplete(page)
                    _fill_after_label(page, "ФИО", fio_val, section_title="Получатель")
                    _close_autocomplete(page)
                else:
                    _fill_after_label(page, "ФИО", rec_fio or rec_company, section_title="Получатель")
                    _close_autocomplete(page)

                _fill_phone_in_section(page, "Получатель", order.get("recipient_phone", ""))
                if order.get("recipient_email"):
                    _fill_after_label(page, "Электронная почта", order["recipient_email"], section_title="Получатель")

                # --- ШАГ 6: БЛОК «ТОВАРЫ» ---
                wlog("7. Заполняю товары (вес, габариты, описание груза)...")
                _fill_after_label(page, "Вес", order.get("weight", "0.5"), section_title="Товары")
                _fill_after_label(page, "Длина", order.get("length", "10"), section_title="Товары")
                _fill_after_label(page, "Ширина", order.get("width", "5"), section_title="Товары")
                _fill_after_label(page, "Высота", order.get("height", "2"), section_title="Товары")
                _fill_cargo_description(page, order.get("description", "ПЛАТЫ"), wlog)

                wlog("-> Опускаюсь вниз и жду загрузку тарифов...")
                page.evaluate("window.scrollBy(0, 500)")
                try:
                    page.wait_for_selector("text=Тарифы", timeout=15000)
                except Exception:
                    page.wait_for_timeout(2000)

                # --- ШАГ 7: БЛОК «ТАРИФЫ» (ЖЁСТКО: КУРЬЕР ЗАБЕРЁТ ПО АДРЕСУ -> В ПВЗ) ---
                _select_tariff_door_to_pvz(page, order.get("tariff", "Экспресс дверь-склад"), wlog)

                # --- ШАГ 8: ДОПОЛНИТЕЛЬНЫЕ УСЛУГИ ---
                if order.get("use_insurance") and order.get("declared_value"):
                    wlog(f"9. Указываю объявленную стоимость ({order['declared_value']})...")
                    _fill_declared_value(page, order["declared_value"], wlog)

                # --- ШАГ 9: ИНФОРМАЦИЯ ОБ ОТПРАВЛЕНИИ ---
                wlog(f"10. Заполняю адрес, дату ({pickup_date}) и время забора ({time_from}-{time_to})...")
                _fill_after_label(
                    page,
                    "Адрес",
                    order.get("pickup_address", "Сущёвская, 21, офис 426"),
                    section_title="Информация об отправлении",
                )
                if order.get("courier_comment"):
                    _fill_after_label(
                        page,
                        "Комментарий для курьера",
                        order["courier_comment"],
                        section_title="Информация об отправлении",
                    )
                _fill_after_label(
                    page,
                    "Дата и время забора",
                    pickup_date,
                    section_title="Информация об отправлении",
                    press_tab=True,
                )
                _select_pickup_time(page, time_from, time_to, wlog)

                if order.get("need_attorney"):
                    _click_in_section(page, "Информация об отправлении", "Курьеру необходима доверенность", timeout=1500)
                if order.get("need_id_doc"):
                    _click_in_section(
                        page,
                        "Информация об отправлении",
                        "Курьеру необходим документ удостоверяющий личность",
                        timeout=1500,
                    )

                # --- ШАГ 10: ВЫБОР ПВЗ ---
                pvz_query = (order.get("pvz_code") or order.get("pvz_address") or "").strip()
                if pvz_query:
                    _select_pvz_on_cdek(page, order.get("pvz_code", ""), order.get("pvz_address", ""), wlog)

                # --- ШАГ 11: КОММЕНТАРИЙ К ЗАКАЗУ (УПД) ---
                wlog("12. Заполняю комментарий к заказу...")
                if order.get("order_comment"):
                    _fill_order_comment(page, order["order_comment"], wlog)

                # Обновляем снимок старых треков прямо перед отправкой (защита при параллельных окнах)
                known_tracks |= _load_known_tracks()

                # --- ШАГ 12: ЗАМОК 2 — СОЗДАНИЕ ЗАКАЗА С ЖЁСТКОЙ ПРОВЕРКОЙ ---
                wlog("13. Нажимаю «СОЗДАТЬ ЗАКАЗ» и проверяю подтверждение СДЭК...")
                created_ok, expected_track = _submit_order_and_verify(page, known_tracks, wlog)
                if not created_ok:
                    raise RuntimeError("Заказ НЕ проведён в СДЭК и НЕ распечатан (см. причину выше).")

                # --- ШАГ 13: ЗАМОК 3 — ТОЛЬКО НОВЫЙ ТРЕК + СВЕРКА ПОЛУЧАТЕЛЯ ---
                pdf_path, track_number = _download_waybill_from_order_list(
                    page,
                    context,
                    copies=3,
                    log=wlog,
                    known_tracks=known_tracks,
                    order=order,
                    expected_track=expected_track,
                    slot_id=slot_id,
                )

                if not track_number:
                    raise RuntimeError("Заказ НЕ появился в СДЭК — печать заблокирована, чтобы не напечатать чужую накладную!")

                if not pdf_path:
                    raise RuntimeError(f"Заказ {track_number} создан, но PDF накладной не скачался — накладная НЕ распечатана!")

                # --- ШАГ 14: ЗАМОК 4 — ФИНАЛЬНЫЙ ЗАПРЕТ НА ДУБЛЬ ТРЕКА ПЕРЕД ПРИНТЕРОМ ---
                with _HISTORY_LOCK:
                    existing_on_disk = _load_history_tracks_unlocked()
                    if track_number in existing_on_disk or track_number in known_tracks:
                        try:
                            os.remove(pdf_path)
                        except Exception:
                            pass
                        raise RuntimeError(
                            f"ОБНАРУЖЕН ДУБЛЬ ТРЕКА {track_number} — печать ЗАБЛОКИРОВАНА, накладная НЕ распечатана!"
                        )

                with _PRINT_LOCK:
                    ok, msg = print_pdf_silent(pdf_path)
                wlog(f"-> {msg}")

                if not ok:
                    raise RuntimeError(f"Заказ {track_number} создан, но НЕ распечатался ({msg})!")

                with _HISTORY_LOCK:
                    add_history_entry(
                        {
                            "recipient": order.get("recipient_company") or order.get("recipient_fio", ""),
                            "city_to": order.get("city_to", ""),
                            "date": pickup_date,
                            "tariff": order.get("tariff", ""),
                            "pvz": pvz_query,
                            "track": track_number,
                            "pdf": os.path.basename(pdf_path),
                            "printed": True,
                        }
                    )

                wlog(f"ГОТОВО! Заказ {track_number} проведён и распечатан.")
                page.wait_for_timeout(3000)
            finally:
                context.close()
    finally:
        _release_profile_slot(slot_id)
