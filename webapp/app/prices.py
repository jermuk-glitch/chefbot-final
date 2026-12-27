"""Ціни й наявність продуктів зі списку покупок у найближчих супермаркетах.

Джерело — відкриті каталоги магазинів на платформі zakaz.ua (NOVUS, METRO, Auchan, Таврія В, ЕКО-маркет,
MegaMarket, Ultramarket, Епіцентр та ін.): ціна, наявність і посилання на товар саме в цьому магазині.
Модель тут не потрібна — нічого не вигадується: що віддав каталог, те й показуємо.

Приватність: координати людини нікуди не передаються. Відстань до магазинів рахуємо на нашому сервері
(координати округлені до ~1 км), а в каталог ідуть лише номер магазину й назва продукту.
"""
from __future__ import annotations

import math
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import httpx

API = "https://stores-api.zakaz.ua"
UA = "ChefBot/1.0 (+https://chefbot-web.onrender.com/help)"
TIMEOUT = 8
STORES_TTL = 12 * 3600
SEARCH_TTL = 3600
MAX_ITEMS = 25
MAX_STORES = 5
MAX_KM = 40
FAR_KM = 150     # немає магазинів поруч — показуємо найближчі в межах 150 км і чесно пишемо відстань

# Мережі з продуктами (алкомаркети, зоо, аптеки й косметика не потрібні для кухні).
SKIP_CHAINS = {"winetime", "okwine", "alcohub", "masterzoo", "biotus", "cosmos", "grono", "onde"}
CHAIN_NAMES = {"novus": "NOVUS", "metro": "METRO", "auchan": "Auchan", "tavriav": "Таврія В", "ekomarket": "ЕКО-маркет",
               "megamarket": "MegaMarket", "ultramarket": "Ultramarket", "epicentr": "Епіцентр", "vostorg": "Восторг",
               "chudomarket": "Чудо-маркет", "kharkiv": "Харків", "ideal": "Ідеал", "torba": "Торба", "zaraz": "Zaraz"}

# Якщо людина не дає доступ до геолокації — обирає місто.
CITIES = {
    "kyiv": ("Київ", 50.4501, 30.5234), "lviv": ("Львів", 49.8397, 24.0297), "odesa": ("Одеса", 46.4825, 30.7233),
    "kharkiv": ("Харків", 49.9935, 36.2304), "dnipro": ("Дніпро", 48.4647, 35.0462), "vinnytsia": ("Вінниця", 49.2331, 28.4682),
    "poltava": ("Полтава", 49.5883, 34.5514), "rivne": ("Рівне", 50.6199, 26.2516), "zhytomyr": ("Житомир", 50.2547, 28.6587),
    "ivanofrankivsk": ("Івано-Франківськ", 48.9226, 24.7111), "chernivtsi": ("Чернівці", 48.2921, 25.9358),
    "kryvyirih": ("Кривий Ріг", 47.9105, 33.3918),
}

_cache: dict = {}
_lock = threading.Lock()


def _cached(key, ttl, fn):
    now = time.time()
    with _lock:
        hit = _cache.get(key)
        if hit and now - hit[0] < ttl:
            return hit[1]
    val = fn()
    with _lock:
        _cache[key] = (now, val)
        if len(_cache) > 5000:  # не даємо кешу рости безмежно
            for k in sorted(_cache, key=lambda k: _cache[k][0])[:1000]:
                _cache.pop(k, None)
    return val


def _get(path: str, params: dict | None = None):
    r = httpx.get(API + path, params=params, timeout=TIMEOUT,
                  headers={"User-Agent": UA, "Accept": "application/json", "Accept-Language": "uk"})
    r.raise_for_status()
    return r.json()


def km(lat1, lng1, lat2, lng2) -> float:
    p = math.pi / 180
    a = (math.sin((lat2 - lat1) * p / 2) ** 2
         + math.cos(lat1 * p) * math.cos(lat2 * p) * math.sin((lng2 - lng1) * p / 2) ** 2)
    return 12742 * math.asin(math.sqrt(a))


def all_stores() -> list[dict]:
    def load():
        out = []
        for s in _get("/stores/"):
            c = (s.get("address") or {}).get("coords") or {}
            if not s.get("is_active") or s.get("retail_chain") in SKIP_CHAINS or "lat" not in c:
                continue
            a = s.get("address") or {}
            out.append({"id": str(s["id"]), "chain": s.get("retail_chain", ""), "name": s.get("name", ""),
                        "chain_name": CHAIN_NAMES.get(s.get("retail_chain"), s.get("name", "").split(" ")[0]),
                        "address": ", ".join(x for x in (a.get("city"), a.get("street"), a.get("building")) if x),
                        "lat": c["lat"], "lng": c["lng"], "hours": s.get("opening_hours") or {}})
        return out
    return _cached("stores", STORES_TTL, load)


def nearest(lat: float, lng: float, limit: int = MAX_STORES, max_km: float = MAX_KM) -> list[dict]:
    rows = []
    for s in all_stores():
        d = km(lat, lng, s["lat"], s["lng"])
        if d <= max_km:
            rows.append(dict(s, km=round(d, 1)))
    rows.sort(key=lambda s: s["km"])
    # не більше двох точок однієї мережі — щоб було з чим порівнювати
    out, per_chain = [], {}
    for s in rows:
        if per_chain.get(s["chain"], 0) < 2:
            out.append(s)
            per_chain[s["chain"]] = per_chain.get(s["chain"], 0) + 1
        if len(out) >= limit:
            break
    return out


_NOISE = re.compile(r"\b(свіж\w*|охолоджен\w*|без шкіри|без кісточок|для подачі|для смаження|за смаком|домашн\w*)\b", re.I)


def clean_query(name: str) -> str:
    """«Цибуля (начинка)» → «цибуля»; «Сіль, білий перець» → «сіль»; «Вершки 20% (соус)» → «вершки 20%»."""
    q = re.sub(r"\(.*?\)", " ", name or "")
    q = re.split(r"[,;—–]| або ", q)[0]
    q = _NOISE.sub(" ", q)
    return re.sub(r"\s+", " ", q).strip().lower()[:60]


def _stem(word: str) -> str:
    return word[:max(3, len(word) - 2)] if len(word) > 4 else word


def _offer(p: dict) -> dict:
    price = (p.get("price") or 0) / 100
    disc = p.get("discount") or {}
    unit = {"kg": "кг", "pcs": "шт"}.get(p.get("unit"), p.get("unit") or "")
    return {"title": p.get("title", ""), "price": round(price, 2), "unit": unit, "in_stock": bool(p.get("in_stock")),
            "old_price": round((disc.get("old_price") or 0) / 100, 2) if disc.get("status") else None,
            "url": p.get("web_url") if str(p.get("web_url", "")).startswith("https://") else None,
            "img": ((p.get("img") or {}).get("s150x150") or "") if str((p.get("img") or {}).get("s150x150", "")).startswith("https://") else ""}


# Ознаки «не того» товару: переробка, снеки, соуси, смаки — коли в списку просто «цибуля» чи «вишня».
_OFF = ("смажен", "сушен", "сублімов", "порей", "чипс", "печив", "сироп", "соус", "в олії", "копчен", "згущ", "лаваш",
        "снек", "цукерк", "батончик", "смак", "ароматиз", "консерв", "паштет", "пюре дитяч", "корм")


def _words(text: str) -> list[str]:
    return re.findall(r"[a-zа-яіїєґ'’]+", (text or "").lower())


def score(title: str, query: str, pos: int = 0) -> float:
    """Наскільки назва товару відповідає продукту зі списку (більше — краще; < 0 — не той товар)."""
    t = (title or "").lower()
    tw = _words(t)
    qw = [w for w in _words(query) if len(w) > 2] or _words(query)
    if not qw:
        return -9
    stems = [_stem(w) for w in qw]
    hits = sum(1 for st in stems if st in t)
    if hits == 0:
        return -9
    sc = 2.0 * hits / len(stems)
    head = " ".join(tw[:2])
    if any(st in head for st in stems):
        sc += 2                       # головне слово на початку назви: «Цибуля ріпчаста», а не «Чипси … з цибулею»
    if tw and tw[0].startswith(stems[-1][:4]):
        sc += 1
    if any(off in t for off in _OFF) and not any(off in query.lower() for off in _OFF):
        sc -= 4
    return sc - 0.15 * pos            # порядок пошуку магазину теж має вагу


def search(store_id: str, query: str) -> dict | None:
    """Найкраща пропозиція магазину: найрелевантніший товар у наявності."""
    if not query:
        return None

    def ask(q):
        data = _get(f"/stores/{store_id}/products/search/", {"q": q, "per_page": 12})
        return data.get("results") or []

    def load():
        try:
            res = ask(query)
            if not res and len(_words(query)) > 1:   # «волоські горіхи» → «горіх»
                res = ask(_stem(_words(query)[-1]))
        except (httpx.HTTPError, ValueError):
            return {"error": True}
        ranked = sorted(((score(p.get("title"), query, i), i, p) for i, p in enumerate(res)), key=lambda x: (-x[0], x[1]))
        ranked = [(sc, p) for sc, _, p in ranked if sc > 0]
        stock = [p for sc, p in ranked if p.get("in_stock")]
        if stock:
            return _offer(stock[0])
        if ranked:
            return dict(_offer(ranked[0][1]), in_stock=False)
        return None
    res = _cached(("q", store_id, query), SEARCH_TTL, load)
    return None if res is None or res.get("error") else res


def compare(items: list[dict], lat: float, lng: float, radius_km: float | None = None) -> dict:
    """items: [{"name", "qty"}]. Повертає магазини поруч, пропозиції по кожному продукту й підсумки.
    radius_km — радіус, який обрала людина (наприклад, 3 км): спершу беремо магазини в ньому. Якщо в радіусі
    жодного магазину з онлайн-цінами — показуємо найближчі до FAR_KM з позначкою far (чесно пишемо відстань)."""
    if radius_km:
        stores = nearest(lat, lng, limit=8 if radius_km <= 10 else MAX_STORES, max_km=radius_km)
    else:
        stores = nearest(lat, lng)
    far = False
    if not stores:
        stores, far = nearest(lat, lng, max_km=FAR_KM), True
    items = [i for i in items if clean_query(i["name"])][:MAX_ITEMS]
    if not stores or not items:
        return {"stores": stores, "rows": [], "best": None, "far": far}
    jobs = [(s["id"], clean_query(i["name"])) for i in items for s in stores]
    with ThreadPoolExecutor(max_workers=8) as ex:
        found = dict(zip(jobs, ex.map(lambda j: search(*j), jobs)))
    rows = []
    for i in items:
        q = clean_query(i["name"])
        offers = {s["id"]: found.get((s["id"], q)) for s in stores}
        avail = {sid: o for sid, o in offers.items() if o and o["in_stock"]}
        best = min(avail, key=lambda sid: avail[sid]["price"]) if avail else None
        rows.append({"name": i["name"], "qty": i.get("qty", ""), "offers": offers, "best": best})
    for s in stores:
        got = [r["offers"][s["id"]] for r in rows if r["offers"].get(s["id"]) and r["offers"][s["id"]]["in_stock"]]
        s["found"] = len(got)
        s["total"] = round(sum(o["price"] for o in got), 2)
        s["cheapest_count"] = sum(1 for r in rows if r["best"] == s["id"])
    # Найвигідніше для всього списку: де є найбільше продуктів, потім — де більше найнижчих цін, потім — менша сума цінників.
    # (Суму цінників не можна чесно назвати «вартістю кошика»: ціни бувають за кг і за штуку.)
    ranked = sorted((s for s in stores if s["found"]), key=lambda s: (-s["found"], -s["cheapest_count"], s["total"]))
    best = ranked[0]["id"] if ranked else None
    return {"stores": stores, "rows": rows, "best": best, "far": far}


def snapshot(result: dict) -> dict:
    """Короткий зліпок цін для моніторингу: {продукт: {магазин: ціна}}."""
    return {r["name"]: {sid: o["price"] for sid, o in r["offers"].items() if o and o["in_stock"]} for r in result["rows"]}


def with_changes(result: dict, previous: dict | None) -> dict:
    """Позначає, що подешевшало чи подорожчало з минулої перевірки."""
    previous = previous or {}
    for r in result["rows"]:
        before = previous.get(r["name"]) or {}
        for sid, o in r["offers"].items():
            if o and sid in before and o["in_stock"]:
                o["delta"] = round(o["price"] - before[sid], 2)
    return result
