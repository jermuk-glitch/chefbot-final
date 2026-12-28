"""Відповіді без нейромережі: коли AI недоступний чи ліміт вичерпано, людина однаково отримує допомогу.

Та сама кулінарна логіка, що й в інструментах агента (kitchen.py): рецепти з бази, міри, замінники, напої.
Нічого не вигадує і нічого не змінює в кабінеті, тому про «запам'ятай» чесно каже, де це зробити.
"""
import re

from . import faq, i18n, kitchen

INTRO = "Нейромережа зараз відпочиває, тож відповідаю з перевіреної бази ChefBot."
HINT = ("Зараз я розумію прості запити: «рецепт борщу на 6 порцій», «чим замінити яйце», "
        "«скільки грамів у 2 склянках борошна», «що випити до лосося».")
_UNIT = r"(склян\w*|чаш\w*|cups?|ст\.?\s?л\w*\.?|столов\w* лож\w*|ч\.?\s?л\w*\.?|чайн\w* лож\w*|мл|кг|г\b|грам\w*|л\b|літр\w*|oz|унці\w*|lb|фунт\w*)"
_WORDS = {"половин": .5, "пів": .5, "одн": 1, "дві": 2, "двох": 2, "два": 2, "три": 3, "трьох": 3, "чотир": 4, "п'ят": 5}
_STOP = {"дай", "мені", "рецепт", "рецепту", "приготувати", "приготуй", "зробити", "страву", "страва", "щось", "порцій", "порції",
         "порцію", "хочу", "можна", "будь", "ласка", "покажи", "знайди", "скільки", "калорій", "калорії", "вечерю", "обід", "що", "яке", "який",
         "яка", "для", "до", "на", "з", "із", "як", "у", "в", "є", "мене", "вино", "напій", "випити", "соус", "подати", "привіт"}


_COL = kitchen.COLLECTIONS
MOODS = [(r"снідан", _COL["Недільний сніданок"]), (r"свічк|романт", _COL["Вечеря при свічках"]), (r"\bсвят", _COL["Родинне свято"]),
         (r"десерт|солодк", lambda r: r.get("category") == "Десерт"), (r"легк", _COL["Легке"]), (r"швидк|нашвидк", _COL["До 20 хвилин"])]


def _unit(u: str) -> str:
    u = u.lower().strip()
    for start, name in (("склян", "склянка"), ("чаш", "чашка"), ("cup", "cup"), ("ст", "ст. л."), ("ч", "ч. л."),
                        ("мл", "мл"), ("кг", "кг"), ("г", "г"), ("л", "л"), ("oz", "oz"), ("унц", "oz"), ("lb", "lb"), ("фунт", "lb")):
        if u.startswith(start):
            return name
    return u


def _servings(text: str) -> int:
    m = re.search(r"(\d{1,2})\s*(?:порц|осіб|люд|чолов|гост)", text)
    return max(1, min(int(m.group(1)), 40)) if m else 0


def _dish(text: str, pool: list[dict]) -> dict | None:
    """Страва, яку людина справді назвала: щонайменше одне змістовне слово має бути в назві."""
    words = [w for w in re.findall(r"[а-яіїєґ'’-]{4,}", text) if w not in _STOP]
    best, score = None, 0
    for r in pool:
        name = kitchen._nz(r["name"])
        starts = [x for x in re.split(r"[\s,()«»-]+", name) if x]
        s = sum(1 for w in words if any(x.startswith(kitchen.stem(w)) for x in starts))
        if s and (s > score or (s == score and len(name) < len(best["name"]))):
            best, score = r, s
    return best if best and score * 2 >= len(words) else None


def _convert(t: str) -> str | None:
    m = re.search(r"(\d+(?:[.,]\d+)?)\s*°?\s*([fcфс])\b", t)
    if m and re.search(r"градус|°|цельс|фаренг|духовк|\d\s*[fф]\b", t):
        f = m.group(2) in "fф"
        r = kitchen.convert(float(m.group(1).replace(",", ".")), "F" if f else "C", "C" if f else "F")
        return f"{m.group(1)} °{'F' if f else 'C'} — це **{r['result']} {r['unit']}**."
    target = re.search(r"скільки\s+(?:це\s+)?(?:буде\s+)?" + _UNIT, t)
    if not target:
        return None
    rest = t[target.end():]
    m = re.search(r"(\d+(?:[.,]\d+)?|[а-яіїє']+)?\s*" + _UNIT, rest)
    if not m:
        return None
    raw = m.group(1) or "1"
    amount = float(raw.replace(",", ".")) if raw[0].isdigit() else next((v for k, v in _WORDS.items() if raw.startswith(k)), 1)
    tail = rest[m.end():]
    ing = next((k for k in sorted(kitchen.DENSITY, key=len, reverse=True)
                if all(kitchen.stem(w) in kitchen._nz(tail) for w in k.split())), "")
    if not ing and re.search(r"[а-яіїє]{3,}", tail):
        ing = re.search(r"[а-яіїє]{3,}", tail).group(0)
    r = kitchen.convert(amount, _unit(m.group(2)), _unit(target.group(1)), ing)
    if "error" in r:
        return "Не можу перевести це точно: густина продукту невідома. Найнадійніше — зважити."
    n = kitchen._fmt(r["result"])
    return f"{m.group(0).strip()}{' · ' + ing if ing else ''} — це **{n} {r['to']}**."


def _recipe(r: dict, servings: int, family, profile) -> str:
    d = kitchen.scaled(r, servings or None)
    out = []
    bad = kitchen.conflicts(r, family, profile)
    if bad:
        out.append("⚠ Не підходить: " + "; ".join(f"{c['хто']} — {', '.join(c['що'])}" for c in bad) + ".")
    out.append(f"**{r['name']}** · {d['servings']} порц. · {r.get('time') or '—'}")
    rows = d["amounts"] or [[i, ""] for i in (d["ingredients"] or [])]
    out.append("\n".join(f"- {a}{' — ' + q if q else ''}" for a, q in rows))
    out.append("\n".join(f"{i}. {x}" for i, x in enumerate(d["steps"], 1)))
    return "\n\n".join(x for x in out if x)


def answer(text: str, pool: list[dict], family: list[dict], profile: dict | None, intro: str | None = None) -> str:
    t = re.sub(r"\s+", " ", re.sub(r"[?!…]+|\.(?=\s|$)", " ", kitchen._norm(text))).strip()
    about = faq.find(t)
    body = f"{about['a']}" if about else _body(t, pool, family, profile)
    return f"{intro or INTRO}\n\n{body}"


def _body(t: str, pool, family, profile) -> str:
    if re.search(r"запам|збережи|алергі|не їм|не люблю|я веган|я вегет", t):
        return ("Зберегти це через чат зараз не можу, тож **нічого не записала**. "
                "Алергії додайте на сторінці «Родина й алергії», дієти й «не люблю» — у «Кабінеті»: вони врахуються одразу.")
    if re.search(r"меню.*(тижд|тижн)|(тижд|тижн).*меню", t):
        return "Меню на тиждень складається й без нейромережі: відкрийте сторінку «Меню» і натисніть «Скласти меню на тиждень»."
    if re.search(r"(додай|додати|поклади).*(покупк|улюблен|список)", t):
        return "Через чат зараз нічого не додаю. Відкрийте рецепт і натисніть «В покупки» або «♡ В улюблені»."
    conv = _convert(t)
    if conv:
        return conv
    t = re.sub(r",?\s*(що|як)\s+(робити|бути)$", "", t)
    m = re.search(r"(?:замін\w*|замість|немає|нема)\s+(?:можна\s+)?([а-яіїєґ' ]+?)(?:\s+(?:в|у|для|на)\s+([а-яіїєґ' ]+))?[?.!,]*$", t)
    if m and re.search(r"замін|замість|немає|нема\b", t):
        res = kitchen.substitute(m.group(1).strip(), (m.group(2) or "").strip())
        opts = res.get("substitutes") or []
        if opts:
            return f"Чим замінити: **{m.group(1).strip()}**\n\n" + "\n".join(
                f"- {o['замінник']} — {o['пропорція']}. Підходить: {o['підходить']}."
                + (f" Нюанс: {o['вплив']}." if o.get("вплив") not in (None, "", "—") else "") for o in opts)
        return "Перевіреного замінника для цього продукту в базі немає, а вигадувати не буду."
    dish = _dish(t, pool)
    if dish and re.search(r"калор|ккал|бжв|кбжв", t):
        n = kitchen.nutrition(dish)
        if n:
            return (f"**{dish['name']}**, одна порція (оцінка): {n['kcal']} ккал · білки {n['protein_g']} г · "
                    f"жири {n['fat_g']} г · вуглеводи {n['carbs_g']} г.")
        return "Для цієї страви замало даних, щоб оцінити калорії."
    if re.search(r"вин[оа]|випити|напі[йї]|напої", t):
        if not dish:
            return "Напишіть назву страви з рецептурника, наприклад «що випити до лосося»."
        ds = kitchen.drinks_for(dish, "вин" in t)
        return f"До страви «{dish['name']}»:\n\n" + "\n".join(f"- {d['name']}" for d in ds)
    if re.search(r"накрити|сервір|стол[ау]|стіл", t):
        s = kitchen.table_style(dish, t)
        return f"**{s['style']}**\n\n" + "\n".join(f"- {k.capitalize()}: {s[k]}." for k in ("скатертина", "посуд", "келихи", "декор", "порада"))
    if "соус" in t:
        s = kitchen.sauce(re.sub(r"як\w*|соус\w*|до|подати", " ", t))
        if s.get("steps"):
            return (f"**{s['name']}** ({s['for']})\n\n" + "\n".join(f"- {a} — {q}" for a, q in s.get("amounts") or [])
                    + "\n\n" + "\n".join(f"{i}. {x}" for i, x in enumerate(s["steps"], 1)))
    mood = next((f for rx, f in MOODS if re.search(rx, t)), None)
    if mood:
        limit = int((profile or {}).get("max_minutes") or 0)
        ok = [r for r in pool if mood(r) and not kitchen.conflicts(r, family, profile)]
        ok.sort(key=lambda r: (bool(limit) and kitchen.minutes(r.get("time")) > limit, kitchen.minutes(r.get("time"))))
        if ok:
            return "Ось що підходить вам і родині:\n\n" + "\n".join(f"- {r['name']} · {r['time']}" for r in ok[:6])
    if dish:
        return _recipe(dish, _servings(t), family, profile)
    # лишаємо тільки слова, з яких справді починаються назви страв чи продуктів: «розкажи про фізику» — не запит на їжу
    known = {x for r in pool for s in [r["name"], r.get("category", ""), *(r.get("ingredients") or [])]
             for x in re.split(r"[\s,()«»-]+", kitchen._nz(s)) if x}
    words = [w for w in re.findall(r"[а-яіїєґ'’-]{3,}", t) if w not in _STOP and any(x.startswith(kitchen.stem(w)) for x in known)]
    if words:
        res = kitchen.search(" ".join(words), words, pool, family, limit=5, profile=profile)
        if res["recipes"]:
            return ("Ось що підходить вам і родині:\n\n"
                    + "\n".join(f"- {x['name']} · {x['time']}" for x in res["recipes"]))
    return HINT


def translate(text: str, lang: str) -> str:
    """Переклад відповіді порядково: позначки списків і жирний шрифт — без змін, решта — через словник інтерфейсу."""
    if lang == i18n.DEFAULT:
        return text
    out = []
    for line in text.split("\n"):
        head, body = re.match(r"(\s*(?:- |\d+\. |⚠ )?)(.*)", line, re.S).groups()
        out.append(head + (i18n.tr(body, lang) if "**" not in body or i18n.norm(body)[0] in i18n.table(lang) else re.sub(r"[^*]+", lambda m: i18n.tr(m.group(0), lang), body)))
    return "\n".join(out)
