"""Усі продуктові магазини й супермаркети в радіусі від людини: супермаркети, магазини біля дому, пекарні,
м'ясні й овочеві крамниці, ринки — в Україні й за кордоном.

Джерело — відкриті дані OpenStreetMap через Overpass API (© учасники OpenStreetMap, ODbL). Тут немає цін:
ціни дає лише каталог zakaz.ua (prices.py), і такі магазини позначаємо «є онлайн-ціни».
Публічні сервери Overpass часто перевантажені (відповідають 429/504) або відхиляють запити (406),
тому пробуємо кілька дзеркал по черзі. Свій список можна задати змінною OVERPASS_URL (через кому).

Приватність: у сервіс карти йде лише точка, округлена до ~500 м, і радіус. Логін, список покупок
і точні координати людини туди не передаються. Відповіді кешуються в пам'яті на 12 годин.
"""
from __future__ import annotations

import os
import threading
import time

import httpx

from .prices import km

MIRRORS = [u.strip() for u in os.getenv("OVERPASS_URL", ",".join((
    "https://overpass-api.de/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
    "https://overpass.private.coffee/api/interpreter",
))).split(",") if u.strip()]
UA = "ChefBot/1.0 (+https://chefbot-web.onrender.com/help)"
TIMEOUT = 20
TTL = 12 * 3600
RADII = (1, 3, 5, 10, 25, 50)        # км; за замовчуванням 3
DEFAULT_RADIUS = 3
MAX_SHOWN = 80

KINDS = {"supermarket": "супермаркет", "convenience": "магазин біля дому", "greengrocer": "овочі й фрукти",
         "butcher": "м'ясо", "bakery": "пекарня", "deli": "делікатеси", "dairy": "молочні продукти",
         "seafood": "риба", "cheese": "сири", "farm": "фермерські продукти", "health_food": "здорове харчування",
         "frozen_food": "заморожені продукти", "pastry": "кондитерська", "spices": "спеції",
         "marketplace": "ринок"}
# Як мережі з онлайн-цінами називаються на карті (бренд або назва).
CHAIN_ALIASES = {"novus": ("novus", "новус"), "metro": ("metro", "метро"), "auchan": ("auchan", "ашан"),
                 "tavriav": ("таврія", "tavria"), "ekomarket": ("еко", "eko"), "megamarket": ("megamarket", "мегамаркет"),
                 "ultramarket": ("ultramarket", "ультрамаркет"), "epicentr": ("епіцентр", "epicentr", "epicentrk"),
                 "vostorg": ("восторг",), "chudomarket": ("чудо",), "ideal": ("ідеал",), "torba": ("торба",)}

_cache: dict[tuple, tuple[float, list]] = {}
_lock = threading.Lock()


def radius_of(value, default: int = DEFAULT_RADIUS) -> int:
    try:
        v = int(float(value))
    except (TypeError, ValueError):
        return default
    return v if v in RADII else default


def query(lat: float, lng: float, meters: int) -> str:
    """Запит Overpass. До 5 км — усі продуктові крамниці; далі — лише супермаркети й ринки,
    інакше у великому місті відповідь розростається до десятків тисяч точок."""
    kinds = "|".join(k for k in KINDS if k != "marketplace") if meters <= 5600 else "supermarket"
    return (f'[out:json][timeout:15];('
            f'nwr(around:{meters},{lat},{lng})["shop"~"^({kinds})$"];'
            f'nwr(around:{meters},{lat},{lng})["amenity"="marketplace"];'
            f');out center tags 3000;')


def _overpass(lat: float, lng: float, meters: int) -> dict:
    q, last = query(lat, lng, meters), None
    for url in MIRRORS:
        try:
            r = httpx.post(url, data={"data": q}, timeout=TIMEOUT,
                           headers={"User-Agent": UA, "Accept": "application/json"})
            r.raise_for_status()
            data = r.json()
            if isinstance(data, dict) and "elements" in data:
                return data
            last = ValueError("not an Overpass answer")
        except (httpx.HTTPError, ValueError) as e:      # перевантажений або недоступний — наступне дзеркало
            last = e
            print(f"[ChefBot] overpass {url}: {type(e).__name__}: {e}")
    raise last or RuntimeError("no Overpass mirrors")


def _parse(data: dict, lat: float, lng: float) -> list[dict]:
    out, seen = [], set()
    for e in data.get("elements") or []:
        t = e.get("tags") or {}
        plat = e.get("lat") or (e.get("center") or {}).get("lat")
        plng = e.get("lon") or (e.get("center") or {}).get("lon")
        kind = KINDS.get(t.get("shop")) or (KINDS["marketplace"] if t.get("amenity") == "marketplace" else None)
        if plat is None or plng is None or not kind:
            continue
        name = t.get("name") or t.get("brand") or ""
        key = (name.lower(), round(plat, 4), round(plng, 4))
        if key in seen:
            continue
        seen.add(key)
        street = " ".join(x for x in (t.get("addr:street"), t.get("addr:housenumber")) if x)
        out.append({"name": name, "brand": t.get("brand", ""), "kind": kind, "lat": plat, "lng": plng,
                    "km": round(km(lat, lng, plat, plng), 2), "address": street, "hours": t.get("opening_hours", "")[:80],
                    "map": f"https://www.openstreetmap.org/?mlat={plat:.5f}&mlon={plng:.5f}#map=18/{plat:.5f}/{plng:.5f}"})
    out.sort(key=lambda s: s["km"])
    return out


def nearby(lat: float, lng: float, radius_km: int = DEFAULT_RADIUS) -> list[dict]:
    """Продуктові магазини в радіусі radius_km від точки, ближчі першими."""
    radius_km = radius_of(radius_km)
    qlat, qlng = round(lat * 200) / 200, round(lng * 200) / 200      # ~500 м: точне місце людини не виходить за межі сайту
    key = (qlat, qlng, radius_km)
    now = time.time()
    with _lock:
        hit = _cache.get(key)
    if hit and now - hit[0] < TTL:
        rows = hit[1]
    else:
        rows = _parse(_overpass(qlat, qlng, int(radius_km * 1000 + 600)), qlat, qlng)
        with _lock:
            if len(_cache) > 500:
                _cache.clear()
            _cache[key] = (now, rows)
    # відстань рахуємо від справжньої точки людини (на нашому сервері) і обрізаємо за радіусом
    res = []
    for s in rows:
        d = round(km(lat, lng, s["lat"], s["lng"]), 2)
        if d <= radius_km:
            res.append(dict(s, km=d))
    res.sort(key=lambda s: s["km"])
    return res[:MAX_SHOWN]


def mark_priced(shops: list[dict], stores: list[dict]) -> None:
    """Позначає магазини з карти, для яких є онлайн-ціни (той самий заклад у каталозі zakaz.ua, до 250 м)."""
    for sh in shops:
        label = f"{sh['name']} {sh['brand']}".lower()
        for st in stores:
            names = CHAIN_ALIASES.get(st["chain"], (st["chain"],))
            if km(sh["lat"], sh["lng"], st["lat"], st["lng"]) <= 0.25 and any(n in label for n in names):
                sh["priced"] = st["id"]
                break
