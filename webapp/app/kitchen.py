"""Кулінарна логіка ChefBot — усе, що має бути точним, рахує код, а не модель.

Дані: 33 перевірені рецепти з фото, соуси, напої, таблиці мір і густин, замінники.
Тут немає жодного виклику моделі: функції детерміновані й покриті тестами.
"""
import json
import re
from pathlib import Path

DATA = json.loads((Path(__file__).parent / "data" / "chefbot.json").read_text(encoding="utf-8"))
RECIPES: list[dict] = DATA["recipes"]
SAUCES: list[dict] = DATA["sauces"]
DRINKS: list[dict] = DATA["drinks"]
DRINK_GROUPS: list[dict] = DATA["drinkGroups"]
MEASURES, OVEN, TIPS = DATA["measures"], DATA["oven"], DATA["tips"]
CATEGORIES = sorted({r["category"] for r in RECIPES})

for r in RECIPES:  # базові рецепти мають ключ r01…r33
    r.setdefault("own", False)


def _norm(s) -> str:
    return str(s or "").lower().replace("’", "'").strip()


def _nz(s) -> str:
    """Нормалізація для пошуку: і/ї/и — одна літера (сирників ≈ сирники)."""
    return re.sub(r"[іїи]", "и", _norm(s))


def stem(word: str) -> str:
    w = _nz(word)
    return w[:4] if len(w) <= 5 else w[:5]


def minutes(t) -> int:
    t = str(t or "")
    h = re.search(r"(\d+)\s*год", t)
    m = re.search(r"(\d+)\s*хв", t)
    total = (int(h.group(1)) * 60 if h else 0) + (int(m.group(1)) if m else 0)
    return total or 999


# ── Алергени і родина ────────────────────────────────────────────────────────
ALLERGENS = {
    "горіхи": {"kw": ["горіх", "фундук", "мигдал", "кешью", "арахіс", "фісташ", "пекан"], "flag": lambda r: bool(r.get("nuts"))},
    "глютен": {"kw": [], "flag": lambda r: not r.get("gluten_free")},
    "молоко": {"kw": ["молок", "вершк", "сир", "сметан", "йогурт", "пармезан", "горгонзол", "крем", "пудинг", "фет", "моцарел", "бринз", "камамбер", "брі", "маскарпоне"]},
    "яйця": {"kw": ["яйц", "яйце", "жовток", "білок"]},
    "риба": {"kw": ["лосос", "форел", "риба", "рибн", "ікр", "тунец", "оселед", "тріск", "мінтай", "хек", "скумбр", "судак", "дорадо", "сибас"]},
    "морепродукти": {"kw": ["кревет", "кальмар", "мідії", "краб"]},
    "мед": {"kw": ["мед"]},
}
ALLERGEN_NAMES = list(ALLERGENS)


def _words(r) -> list[str]:
    raw = list(r.get("ingredients") or []) + [a[0] for a in (r.get("amounts") or [])]
    return [w for x in raw for w in re.split(r"[\s,·()«»\"'.:;/-]+", _norm(x)) if w]


def recipe_allergens(r) -> list[str]:
    w = _words(r)
    out = []
    for name, rule in ALLERGENS.items():
        flag = rule.get("flag")
        if (flag and flag(r)) or any(x.startswith(k) for k in rule["kw"] for x in w):
            out.append(name)
    return out


# ── Дієти (стилі харчування, не лікувальні) ──────────────────────────────────
MEAT_RE = re.compile(r"курк|кур'|курят|куряч|свин|ялов|фарш|м'яс|м’яс|бекон|ковбас|сердечк|теля|індич|качк|шинк|ростбіф|печінк|баранин|сосиск|ребр|крильц|стегн|гуляш", re.I)
SUGAR_RE = re.compile(r"цукор|цукров|мед\b|медов|сироп|шоколад|згущ|ваніл\w* пудинг|крем", re.I)


def _text_of(r) -> str:
    return " ".join([r.get("name", "")] + list(r.get("ingredients") or []) + [a[0] for a in (r.get("amounts") or [])])


def _has_meat(r) -> bool:
    return not r.get("vegetarian") and bool(MEAT_RE.search(_text_of(r)))


def _nut(r, key):
    n = nutrition(r)
    return None if n is None else n[key]


DIETS = {
    "вегетаріанська": ("без м'яса й риби", lambda r: bool(r.get("vegetarian"))),
    "веганська": ("без продуктів тваринного походження",
                  lambda r: bool(r.get("vegetarian")) and not {"молоко", "яйця", "мед", "риба", "морепродукти"} & set(recipe_allergens(r))),
    "пескетаріанська": ("риба й морепродукти так, м'ясо — ні", lambda r: bool(r.get("vegetarian")) or not _has_meat(r)),
    "без глютену": ("без пшениці, жита, ячменю", lambda r: bool(r.get("gluten_free"))),
    "без лактози": ("без молока, вершків, сиру", lambda r: "молоко" not in recipe_allergens(r)),
    "без цукру": ("без цукру, меду, сиропів", lambda r: not SUGAR_RE.search(_text_of(r))),
    "низьковуглеводна": ("до 20 г вуглеводів на порцію", lambda r: (_nut(r, "carbs_g") or 999) <= 20),
    "легка": ("до 450 ккал на порцію", lambda r: (_nut(r, "kcal") or 9999) <= 450),
    "високобілкова": ("від 25 г білка на порцію", lambda r: (_nut(r, "protein_g") or 0) >= 25),
}
DIET_NAMES = list(DIETS)
NEEDS_NUTRITION = {"низьковуглеводна", "легка", "високобілкова"}


def diet_violations(r, diets: list[str]) -> list[str]:
    return [d for d in diets or [] if d in DIETS and not DIETS[d][1](r)]


def fits_diets(r) -> list[str]:
    return [d for d in DIETS if DIETS[d][1](r)]


def dislike_hits(r, dislikes: list[str]) -> list[str]:
    text = _nz(_text_of(r))
    return [d for d in dislikes or [] if d.strip() and stem(d) in text]


def conflicts(r, family: list[dict], profile: dict | None = None) -> list[dict]:
    """Хто не може чи не хоче їсти цю страву і чому.
    family: [{name, allergies, vegetarian}]; profile: {name, diets, dislikes} — власник кабінету."""
    a = recipe_allergens(r)
    out = []
    if profile:
        what = [f"дієта: {d}" for d in diet_violations(r, profile.get("diets", []))]
        what += [f"не любить: {d}" for d in dislike_hits(r, profile.get("dislikes", []))]
        if what:
            out.append({"хто": profile.get("name") or "я", "що": what})
    for m in family:
        what = [x for x in m.get("allergies", []) if x in a]
        if m.get("vegetarian") and not r.get("vegetarian"):
            what.append("не вегетаріанське")
        if what:
            out.append({"хто": m.get("name") or "член родини", "що": what})
    return out


def profile_summary(profile: dict | None) -> str:
    if not profile:
        return "не заповнено"
    parts = []
    if profile.get("name"):
        parts.append(f"ім'я: {profile['name']}")
    if profile.get("diets"):
        parts.append("дієти: " + ", ".join(profile["diets"]))
    if profile.get("dislikes"):
        parts.append("не любить: " + ", ".join(profile["dislikes"]))
    if profile.get("skill"):
        parts.append(f"рівень: {profile['skill']}")
    if profile.get("max_minutes"):
        parts.append(f"у будні — до {profile['max_minutes']} хв")
    return "; ".join(parts) or "не заповнено"


def family_summary(family: list[dict]) -> str:
    if not family:
        return "не вказано"
    return "; ".join(
        f"{m.get('name') or 'хтось'}: "
        + (", ".join(m.get("allergies", []) + (["вегетаріанець"] if m.get("vegetarian") else [])) or "без обмежень")
        for m in family)


# ── Добірки ──────────────────────────────────────────────────────────────────
COLLECTIONS = {
    "Недільний сніданок": lambda r: r.get("category") == "Сніданок",
    "Вечеря при свічках": lambda r: bool(re.search(r"лосос|форел|кревет|стейк|паста|париж|сирною шапкою|ікорн", r["name"], re.I)),
    "Родинне свято": lambda r: r.get("category") in ("Святкове", "Родинне"),
    "До 20 хвилин": lambda r: minutes(r.get("time")) <= 20,
    "Легке": lambda r: r.get("category") in ("Легке", "Овочеве") or bool(re.search(r"салат|суфле|омлет", r["name"], re.I)),
}


# ── Пошук ────────────────────────────────────────────────────────────────────
def all_recipes(own: list[dict] | None = None) -> list[dict]:
    return RECIPES + list(own or [])


def find_recipe(name: str, pool: list[dict]) -> dict | None:
    n = _norm(name)
    if not n:
        return None
    for r in pool:
        if _norm(r["name"]) == n or r.get("key") == n:
            return r
    for r in pool:
        if n in _norm(r["name"]):
            return r
    stems = [stem(w) for w in n.split() if len(w) > 3]
    if not stems:
        return None
    best, score = None, 0
    for r in pool:
        nm = _nz(r["name"])
        s = sum(2 for st in stems if st in nm)
        if s > score:
            best, score = r, s
    return best


def search(query: str = "", have: list[str] | None = None, pool: list[dict] | None = None,
           family: list[dict] | None = None, limit: int = 5, profile: dict | None = None,
           diets: list[str] | None = None) -> dict:
    """diets — разова дієта з запиту («щось веганське»), profile — постійні дієти й «не люблю» власника кабінету."""
    pool = pool or RECIPES
    family = family or []
    extra = [d for d in (diets or []) if d in DIETS]
    if extra:
        pool = [r for r in pool if not diet_violations(r, extra)]
    q = [stem(w) for w in _norm(query).split() if len(w) > 2]
    have = [_norm(h) for h in (have or []) if _norm(h)]
    scored = []
    for r in pool:
        name, text = _nz(r["name"]), _nz(" ".join([r["name"], r.get("category", ""), r.get("description", "")]))
        ings = [_nz(i) for i in (r.get("ingredients") or [])]
        s = 0
        s += sum(4 if w in name else 2 if w in text else 0 for w in q)
        s += sum(1 for h in have if any(stem(h) in i for i in ings))
        if s > 0 or (not q and not have):
            scored.append((s, r))
    scored.sort(key=lambda x: -x[0])
    found, excluded = [], []
    for s, r in scored:
        c = conflicts(r, family, profile)
        if c:
            excluded.append({"name": r["name"], "conflicts": c})
            continue
        missing = [i for i in (r.get("ingredients") or []) if have and not any(stem(h) in _nz(i) for h in have)]
        found.append({"name": r["name"], "key": r["key"], "time": r.get("time"), "servings": r.get("servings"),
                      "category": r.get("category"), "description": r.get("description"),
                      "missing_ingredients": missing if have else None})
    return {"found": len(found[:limit]), "diet_filter": extra or None, "profile": profile_summary(profile),
            "family": family_summary(family), "recipes": found[:limit], "excluded_for_family": excluded[:5],
            "message": None if found else "У базі немає страв, що підходять під запит, дієти й алергії родини."}


# ── Порції: кожну кількість множить код ──────────────────────────────────────
FRAC = {"½": .5, "¼": .25, "¾": .75}


def _first_number(q: str):
    s = re.sub(r"(\d)?([½¼¾])", lambda m: str(int(m.group(1) or 0) + FRAC[m.group(2)]), str(q))
    m = re.search(r"(\d+(?:[.,]\d+)?)(?:\s*[–-]\s*(\d+(?:[.,]\d+)?))?", s)
    if not m:
        return None, s
    v = float(m.group(1).replace(",", "."))
    if m.group(2):
        v = (v + float(m.group(2).replace(",", "."))) / 2
    return v, s


def _fmt(x: float) -> str:
    if abs(x - round(x)) < 0.05:
        return str(int(round(x)))
    whole, frac = divmod(x, 1)
    for f, sym in ((.5, "½"), (.25, "¼"), (.75, "¾")):
        if abs(frac - f) < 0.05:
            return (str(int(whole)) if whole else "") + sym
    return f"{x:.1f}".replace(".", ",")


def scale_qty(qty: str, k: float) -> str:
    q = str(qty)
    if k == 1 or re.search(r"смак|щіпк|дрібк|подачі|^—$", q.lower()):
        return q
    v, s = _first_number(q)
    if v is None:
        return q
    unit = re.sub(r"^[\s\d.,½¼¾–-]+", "", s).strip()
    x = v * k
    if re.search(r"^(г|мл)\b", unit) and x >= 20:
        x = round(x / 5) * 5
    return f"{_fmt(x)} {unit}".strip()


def base_servings(r) -> int:
    try:
        return max(1, int(float(str(r.get("servings") or 4))))
    except ValueError:
        return 4


def scaled(r, servings: int | None = None) -> dict:
    base = base_servings(r)
    n = servings or base
    k = n / base
    amounts = [[a, scale_qty(q, k)] for a, q in (r.get("amounts") or [])]
    return {"name": r["name"], "key": r.get("key"), "servings": n, "base_servings": base, "time": r.get("time"),
            "amounts": amounts, "ingredients": r.get("ingredients"), "steps": r.get("steps") or [],
            "allergens": recipe_allergens(r),
            "note": None if amounts else "Точних кількостей для цієї страви в базі немає — не вигадуй їх, назви лише продукти."}


# ── Міри й температура ───────────────────────────────────────────────────────
VOLUME_ML = {"мл": 1, "ml": 1, "л": 1000, "l": 1000, "склянка": 250, "склянки": 250, "склянок": 250,
             "cup": 240, "cups": 240, "чашка": 240, "чашки": 240, "ст. л.": 15, "ст.л.": 15, "столова ложка": 15,
             "tbsp": 15, "ч. л.": 5, "ч.л.": 5, "чайна ложка": 5, "tsp": 5, "fl oz": 29.57}
MASS_G = {"г": 1, "g": 1, "грам": 1, "грамів": 1, "кг": 1000, "kg": 1000, "oz": 28.35, "унція": 28.35,
          "lb": 453.6, "фунт": 453.6}
DENSITY = {"вода": 1.0, "молоко": 1.02, "борошно": 0.53, "цукор": 0.85, "цукрова пудра": 0.5, "сіль": 1.2,
           "рис": 0.77, "олія": 0.91, "вершкове масло": 0.91, "мед": 1.42, "какао": 0.35, "крохмаль": 0.53,
           "сметана": 1.0, "вершки": 1.0, "крупа": 0.75}


def _unit_key(u: str, table: dict) -> str | None:
    u = _norm(u)
    if u in table:
        return u
    if u in VOLUME_ML or u in MASS_G:
        return None
    for k in table:
        if len(k) >= 3 and len(u) >= 3 and (u.startswith(k) or k.startswith(u)):
            return k
    return None


def convert(amount: float, from_unit: str, to_unit: str, ingredient: str = "") -> dict:
    f, t = _norm(from_unit).replace("°", ""), _norm(to_unit).replace("°", "")
    if f in ("f", "фаренгейт") and t in ("c", "с", "цельсій"):
        return {"result": round((amount - 32) * 5 / 9), "unit": "°C"}
    if f in ("c", "с", "цельсій") and t in ("f", "фаренгейт"):
        return {"result": round(amount * 9 / 5 + 32), "unit": "°F"}
    fv, tv, fm, tm = _unit_key(f, VOLUME_ML), _unit_key(t, VOLUME_ML), _unit_key(f, MASS_G), _unit_key(t, MASS_G)
    if fv and tv:
        res = amount * VOLUME_ML[fv] / VOLUME_ML[tv]
    elif fm and tm:
        res = amount * MASS_G[fm] / MASS_G[tm]
    elif (fv and tm) or (fm and tv):
        ing = _norm(ingredient)
        dens = next((v for k, v in DENSITY.items() if ing and (k in ing or ing in k)), None)
        if dens is None:
            return {"error": "unknown_density",
                    "message": f"Густина продукту «{ingredient or 'не вказано'}» невідома — точно перевести об'єм у вагу не можна. "
                               "Порадь зважити. Відомі продукти: " + ", ".join(DENSITY)}
        res = amount * VOLUME_ML[fv] * dens / MASS_G[tm] if fv else amount * MASS_G[fm] / dens / VOLUME_ML[tv]
    else:
        return {"error": "unknown_unit", "message": f"Невідома одиниця: «{from_unit}» або «{to_unit}»."}
    return {"amount": amount, "from": from_unit, "to": to_unit, "ingredient": ingredient, "result": round(res, 1)}


# ── Замінники ────────────────────────────────────────────────────────────────
SUBSTITUTES = {
    "яйце": [
        {"замінник": "1 ст. л. меленого льону + 3 ст. л. води (настояти 10 хв)", "пропорція": "на 1 яйце",
         "підходить": "випічка, оладки, сирники", "вплив": "щільніша текстура; не для омлету чи безе"},
        {"замінник": "½ стиглого банана (≈50 г)", "пропорція": "на 1 яйце",
         "підходить": "лише солодка випічка", "вплив": "банановий смак; для сирників і несолодкого не радимо"},
        {"замінник": "60 г натурального йогурту", "пропорція": "на 1 яйце",
         "підходить": "кекси, млинці", "вплив": "м'якша, вологіша текстура"},
    ],
    "вершкове масло": [
        {"замінник": "рослинна олія", "пропорція": "¾ від маси масла", "підходить": "кекси, смаження",
         "вплив": "менше вершкового смаку; для пісочного тіста не підходить"},
        {"замінник": "кокосова олія", "пропорція": "1:1", "підходить": "випічка, веганські страви",
         "вплив": "легкий кокосовий присмак"},
    ],
    "молоко": [
        {"замінник": "вівсяне / мигдальне молоко", "пропорція": "1:1", "підходить": "млинці, каші, випічка",
         "вплив": "майже не змінює результат (мигдальне — не для алергії на горіхи)"},
        {"замінник": "вода + 1 ст. л. олії на 250 мл", "пропорція": "1:1", "підходить": "тісто",
         "вплив": "менш ніжна текстура"},
    ],
    "сметана": [{"замінник": "грецький йогурт", "пропорція": "1:1", "підходить": "соуси, борщ, випічка",
                 "вплив": "кисліший смак; у гарячий соус — наприкінці"}],
    "вершки": [{"замінник": "молоко + вершкове масло (3:1)", "пропорція": "1:1", "підходить": "соуси",
                "вплив": "не збиваються у крем"},
               {"замінник": "кокосові вершки", "пропорція": "1:1", "підходить": "соуси без молока",
                "вплив": "кокосовий присмак"}],
    "борошно пшеничне": [
        {"замінник": "рисове борошно + 1 ч. л. крохмалю на 100 г", "пропорція": "1:1",
         "підходить": "млинці, сирники (без глютену)", "вплив": "крихкіша текстура"},
        {"замінник": "вівсяне борошно", "пропорція": "1:1,2", "підходить": "оладки, печиво",
         "вплив": "горіховий смак, щільніше тісто"}],
    "цукор": [{"замінник": "мед", "пропорція": "¾ від маси цукру, рідини на 2 ст. л. менше",
               "підходить": "випічка, напої", "вплив": "швидше рум'яниться — температуру на 10–15 °C нижче"}],
    "горіхи": [{"замінник": "насіння соняшнику або гарбуза", "пропорція": "1:1", "підходить": "салати, випічка",
                "вплив": "схожий хрусткий акцент без горіхів"}],
    "вершковий сир": [{"замінник": "маскарпоне або густий грецький йогурт", "пропорція": "1:1",
                       "підходить": "креми, чизкейки", "вплив": "маскарпоне жирніший, йогурт кисліший"}],
}
SUB_ALIASES = {"яйця": "яйце", "яєць": "яйце", "масло": "вершкове масло", "борошно": "борошно пшеничне",
               "пшеничне борошно": "борошно пшеничне", "вершків": "вершки", "горіх": "горіхи"}


def substitute(ingredient: str, dish: str = "") -> dict:
    key = SUB_ALIASES.get(_norm(ingredient), _norm(ingredient))
    match = next((k for k in SUBSTITUTES if k == key or key in k or k in key), None)
    if not match:
        st = stem(key)
        match = next((k for k in SUBSTITUTES if any(stem(w) == st for w in k.split())), None) if len(key) > 3 else None
    if not match:
        return {"found": 0, "ingredient": ingredient, "message": "Перевірених замінників у базі немає — не вигадуй."}
    return {"found": len(SUBSTITUTES[match]), "ingredient": match, "dish": dish, "substitutes": SUBSTITUTES[match]}


# ── Соуси й напої ────────────────────────────────────────────────────────────
def sauce(query: str = "") -> dict:
    q = _norm(query)
    if not q:
        return {"sauces": [{"name": s["name"], "for": s["for"]} for s in SAUCES]}
    stems = [stem(w) for w in q.split() if len(w) > 2]
    s = (next((s for s in SAUCES if any(st in _nz(s["for"]) for st in stems)), None)
         or next((s for s in SAUCES if any(st in _nz(s["name"]) for st in stems)), None))
    if not s:
        return {"error": "Такого соусу в бібліотеці немає.", "available": [x["name"] for x in SAUCES]}
    return {"name": s["name"], "for": s["for"], "time": s.get("time"), "amounts": s.get("amounts"), "steps": s.get("steps")}


def drinks_for(r, wine_first: bool = False) -> list[dict]:
    keys = [_norm(x) for x in (r.get("ingredients") or [])] + [_norm(r.get("category"))]
    scored = []
    for d in DRINKS:
        s = 0.5 if "*" in d["pairs"] else sum(1 for k in d["pairs"] if any(k in x or x in k for x in keys))
        if s > 0:
            scored.append((s, d))
    picks = [d for _, d in sorted(scored, key=lambda x: -x[0])]
    if wine_first:
        picks = [d for d in picks if d["group"] == "wine"] + [d for d in picks if d["group"] != "wine"]
    top = picks[:3]
    if not any(d["group"] != "wine" for d in top):
        soft = next((d for d in picks if d["group"] != "wine"), next(d for d in DRINKS if d["group"] != "wine"))
        top = top[:2] + [soft]
    return top


# ── КБЖВ (оцінка за таблицею продуктів на 100 г) ─────────────────────────────
NUT = [
    ("печінк", 136, 20, 4, 1),
    ("цукрова пудра", 399, 0, 0, 100), ("крохмаль", 381, 0, 0, 91), ("вершковий сир", 342, 6, 34, 4),
    ("вершкове масло", 748, .5, 82, .8), ("масло", 748, .5, 82, .8), ("оливкова олія", 899, 0, 100, 0),
    ("олія", 899, 0, 100, 0), ("кисломолочний сир", 121, 17, 5, 1.8), ("пармезан", 392, 33, 28, 0),
    ("горгонзола", 353, 19, 31, 1), ("сир", 380, 28, 29, 1), ("вершки", 205, 2.8, 20, 3.7),
    ("сметана", 206, 2.8, 20, 3.2), ("молоко", 60, 3, 3.2, 4.7), ("йогурт", 66, 5, 1.5, 6),
    ("яйце", 157, 12.7, 11.5, .7), ("яйця", 157, 12.7, 11.5, .7), ("жовток", 322, 16, 27, 3.6),
    ("борошно", 364, 10, 1, 76), ("цукор", 399, 0, 0, 100), ("мед", 329, .8, 0, 81),
    ("фетучині", 350, 12, 1.5, 71), ("макарони", 350, 12, 1.5, 71), ("паста", 350, 12, 1.5, 71),
    ("рис", 344, 7, 1, 79), ("куряче філе", 113, 23.6, 1.9, .4), ("курка", 190, 19, 12, 0),
    ("філе", 113, 23.6, 1.9, .4), ("яловичин", 187, 19, 12, 0), ("стейк", 250, 26, 16, 0),
    ("свинина", 242, 16, 21, 0), ("фарш", 254, 17, 20, 0), ("лосос", 208, 20, 13, 0), ("форел", 141, 20, 6, 0),
    ("риба", 90, 19, 1, 0), ("кревет", 95, 20, 1, 0), ("ікра", 263, 25, 17, 4), ("картопля", 77, 2, .4, 17),
    ("морква", 35, 1.3, .1, 7), ("цибуля", 41, 1.4, 0, 8), ("часник", 149, 6, .5, 33),
    ("томатна паста", 82, 4.8, .5, 19), ("томати", 20, 1, .2, 4), ("помідор", 20, 1, .2, 4),
    ("капуста", 27, 1.8, .1, 4.7), ("перець", 26, 1.3, .3, 5), ("шпинат", 22, 2.9, .3, 2),
    ("печериці", 27, 4.3, 1, .1), ("гриби", 27, 4.3, 1, .1), ("кабачок", 24, .6, .3, 4.6),
    ("банан", 89, 1.1, .3, 23), ("авокадо", 160, 2, 15, 9), ("горіхи", 654, 15, 65, 14),
    ("соєвий соус", 53, 6, 0, 6.6), ("вода", 0, 0, 0, 0), ("бульйон", 4, .5, .2, 0),
    ("буряк", 43, 1.6, .2, 10), ("квасоля", 100, 7, .5, 15), ("сочевиця", 352, 25, 1, 60), ("нут", 139, 7, 2.6, 20),
    ("гарбуз", 26, 1, .1, 6.5), ("імбир", 80, 1.8, .8, 18), ("гречка", 343, 13, 3.4, 72), ("тунець", 116, 26, 1, 0),
    ("тріска", 82, 18, .7, 0), ("броколі", 34, 2.8, .4, 7), ("огірок", 15, .7, .1, 3), ("салат", 15, 1.4, .2, 3),
    ("фета", 264, 14, 21, 4), ("оливки", 115, .8, 10.7, 6), ("лимонний сік", 22, .4, .2, 7), ("лимон", 29, 1, .3, 9),
    ("шоколад", 546, 5, 31, 61), ("какао", 228, 20, 14, 58), ("яблук", 52, .3, .2, 14), ("вівсян", 366, 12, 6, 62),
    ("манн", 333, 10, 1, 71), ("родзинки", 299, 3, .5, 79),
    ("куряч", 200, 18, 14, 0), ("баранин", 250, 17, 20, 0), ("ребр", 290, 17, 25, 0), ("ковбас", 300, 13, 27, 1),
    ("сосиск", 260, 11, 24, 2), ("мінтай", 72, 16, 1, 0), ("локшин", 350, 12, 1.5, 72), ("горох", 300, 20, 2, 53),
    ("горошок", 80, 5, .4, 14), ("баклажан", 24, 1, .2, 6), ("селер", 16, .7, .2, 3), ("маслини", 115, .8, 10.7, 6),
    ("каперс", 23, 2.4, .9, 5), ("моцарел", 280, 22, 22, 2), ("камамбер", 300, 20, 24, .5), ("соус теріякі", 89, 6, 0, 16),
    ("виноградн", 93, 5.6, 2, 17), ("гранат", 83, 1.7, 1.2, 19), ("чорнослив", 240, 2.2, .4, 64), ("цедр", 97, 1.5, .2, 25),
    ("гірчиц", 140, 6, 8, 6), ("оцет", 19, 0, 0, .3), ("кінз", 23, 2, .5, 4), ("зелень", 30, 2.5, .5, 5),
    ("кріп", 43, 3.5, 1, 7), ("петрушк", 36, 3, .8, 6), ("базилік", 23, 3, .6, 3),
]
PIECE = {"яблук": 180, "яйц": 55, "яйце": 55, "цибул": 90, "морк": 80, "картопл": 120, "перець": 150, "банан": 120,
         "зубчик": 5, "лосос": 150, "філе": 180, "стейк": 220, "помідор": 120, "лимон": 100}


def grams(name: str, qty: str):
    q = _norm(qty)
    if re.search(r"смак|щіпк|дрібк|подачі|^—$", q):
        return 0
    inner = re.search(r"\((\d+(?:[.,]\d+)?)\s*(г|мл)\)", q)  # «1 банка (400 г)» — беремо вагу з дужок
    if inner:
        return float(inner.group(1).replace(",", "."))
    v, s = _first_number(q)
    if v is None:
        return None
    n = _norm(name)
    if re.search(r"ст\.?\s?л", s):  # ложки першими: «л» у «ст. л.» — не літр
        return v * (10 if re.search(r"борошн|цукор|крохмал", n) else 15)
    if re.search(r"ч\.?\s?л", s):
        return v * 5
    if re.search(r"кг|\bл\b|літр", s) and "мл" not in s:
        return v * 1000
    if re.search(r"(^|\d|\s)(г|мл)\b", s):
        return v
    if re.search(r"склянк|cup", s):
        return v * 200
    for unit, g in (("зубчик", 5), ("пучок", 40), ("банк", 400), ("головк", 700)):
        if unit in s:
            return v * g
    k = next((p for p in PIECE if p in n), None)
    return v * PIECE[k] if k else None


def nutrition(r) -> dict | None:
    k = p = f = c = 0.0
    known = total = 0
    for name, qty in r.get("amounts") or []:
        total += 1
        g = grams(name, qty)
        if g == 0:
            known += 1
            continue
        row = next((x for x in NUT if x[0] in _norm(name)), None)
        if g is None or row is None:
            continue
        known += 1
        k += row[1] * g / 100; p += row[2] * g / 100; f += row[3] * g / 100; c += row[4] * g / 100
    if not total or known / total < .6:
        return None
    s = base_servings(r)
    return {"kcal": round(k / s / 10) * 10, "protein_g": round(p / s), "fat_g": round(f / s), "carbs_g": round(c / s),
            "source": f"оцінка за таблицею продуктів, враховано {known} з {total} інгредієнтів"}


# ── Валідатор чисел у відповіді моделі ───────────────────────────────────────
UNITS = (r"(грам\w*|г|кілограм\w*|кг|мілілітр\w*|мл|літр\w*|л|°\s?[CFС]|градус\w*|ккал|калорі\w*"
         r"|хвилин\w*|хв|секунд\w*|с|год\w*|шт|ст\.\s?л\.|ч\.\s?л\.)")


def _nums(t: str) -> set[str]:
    t = re.sub(r"(\d)?([½¼¾])", lambda m: str(int(m.group(1) or 0) + FRAC[m.group(2)]), str(t))
    return {str(float(x.replace(",", "."))) for x in re.findall(r"\d+(?:[.,]\d+)?", t)}


def verify_numbers(answer: str, tool_outputs: list[str], user_text: str = "") -> list[str]:
    """Числа з одиницями у відповіді, яких немає ні в даних інструментів, ні в запиті людини."""
    facts = _nums(" ".join(tool_outputs)) | _nums(user_text)
    bad = []
    pattern = rf"(\d+(?:[.,]\d+)?)(?:\s*[–-]\s*(\d+(?:[.,]\d+)?))?\s*{UNITS}(?![а-яіїєґa-z])"
    for m in re.finditer(pattern, answer, flags=re.I):
        nums = [x for x in (m.group(1), m.group(2)) if x]
        if any(str(float(x.replace(",", "."))) not in facts for x in nums):
            bad.append(m.group(0).strip())
    return sorted(set(bad))


def merge_qty(existing: str, new: str) -> str:
    """Складає однакові одиниці в списку покупок: «200 г» + «150 г» = «350 г»."""
    a, sa = _first_number(existing)
    b, sb = _first_number(new)
    ua = re.sub(r"^[\s\d.,½¼¾–-]+", "", sa).strip()
    ub = re.sub(r"^[\s\d.,½¼¾–-]+", "", sb).strip()
    if a is not None and b is not None and ua == ub:
        return f"{_fmt(a + b)} {ua}".strip()
    return f"{existing} + {new}" if existing else new
