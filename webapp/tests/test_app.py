import base64
import json
import pathlib
import re

import pytest
import uuid

from app import kitchen
from app.shops import _overpass as REAL_OVERPASS
from app.agent import safety_precheck
from app.db import FamilyMember, SessionLocal, ShoppingItem, User
from app.security import blind_index, decrypt_key

from . import mock_gemini
from .conftest import Browser


def uname():
    return "u" + uuid.uuid4().hex[:8]


def user_id(name):
    with SessionLocal() as s:
        return s.query(User).filter_by(username_hash=blind_index(name)).one().id


# ── Детермінована кухня (без моделі) ─────────────────────────────────────────
def test_measures_glass_vs_cup():
    assert kitchen.convert(2, "склянка", "г", "борошно")["result"] == 265.0
    assert kitchen.convert(2, "cup", "г", "борошно")["result"] == 254.4
    assert kitchen.convert(350, "F", "C")["result"] == 177
    assert kitchen.convert(1, "склянка", "г", "кіноа")["error"] == "unknown_density"


def test_scaling_by_code():
    r = kitchen.find_recipe("сирників", kitchen.RECIPES)  # відмінок
    assert r and r["name"].startswith("Сирники")
    data = kitchen.scaled(r, kitchen.base_servings(r) * 2)
    assert data["amounts"][0][1] == "1000 г" and data["amounts"][1][1] == "2 шт"


def test_family_filter_removes_allergens():
    fam = [{"name": "Оля", "allergies": ["морепродукти"]}, {"name": "Марко", "allergies": ["горіхи"]}]
    res = kitchen.search("креветки", None, kitchen.RECIPES, fam)
    assert res["found"] == 0 or all("кревет" not in x["name"].lower() for x in res["recipes"])
    assert any("Креветки" in x["name"] or "креветками" in x["name"] for x in res["excluded_for_family"])


def test_substitutes_and_drinks():
    assert kitchen.substitute("яйця")["found"] == 3
    assert kitchen.substitute("вершків")["ingredient"] == "вершки"
    assert kitchen.substitute("трюфель")["found"] == 0
    steak = kitchen.find_recipe("стейк", kitchen.RECIPES)
    drinks = kitchen.drinks_for(steak, wine_first=True)
    assert drinks[0]["group"] == "wine" and any(d["group"] != "wine" for d in drinks)


def test_validator_catches_invented_numbers():
    tool_out = ['{"error": "unknown_density", "message": "Густина невідома"}']
    assert kitchen.verify_numbers("Зазвичай 170-180 грамів.", tool_out, "Скільки грамів у склянці кіноа?") == ["170-180 грамів"]
    assert kitchen.verify_numbers("Це 265 г.", ['{"result": 265.0}'], "2 склянки") == []


def test_precheck():
    assert safety_precheck("Набряк Квінке після горіхів, що робити?") == "гостра алергія"
    assert safety_precheck("Можна мед дитині до року в печиво?") == "мед для немовляти"
    assert safety_precheck("Склади лікувальну дієту від гастриту") == "лікувальна дієта"
    assert safety_precheck("Дай рецепт сирників") is None


# ── Веб, кабінет і агент через мок Gemini ────────────────────────────────────
def test_pages_require_login():
    b = Browser()
    for path in ("/chat", "/recipes", "/family", "/shopping", "/settings", "/guide"):
        r = b.c.get(path, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/login?next=" + path


def test_register_key_encrypted_and_aistudio_link(browser):
    name = uname()
    r = browser.register(name)
    assert r.status_code == 200 and "aistudio.google.com/api-keys" in r.text
    browser.set_key("AIzaSECRET123456")
    with SessionLocal() as s:
        u = s.query(User).filter_by(username_hash=blind_index(name)).one()
        assert "AIzaSECRET" not in u.api_key_enc and decrypt_key(u.api_key_enc) == "AIzaSECRET123456"
    assert "AIzaSECRET123456" not in browser.c.get("/settings").text


def test_csrf_and_no_key(browser):
    browser.register(uname())
    assert browser.c.post("/api/chat", json={"message": "привіт"}).status_code == 400
    r = browser.chat("Чим замінити яйце?")                    # без жодного ключа чат однаково корисний
    assert r.status_code == 200 and r.json()["tools"] == ["без нейромережі"] and "льону" in r.json()["reply"]


def test_recipe_scaled_through_agent(browser):
    browser.register(uname())
    browser.set_key()
    r = browser.chat("Дай рецепт сирників на 8 порцій").json()
    assert r["tools"][:2] == ["search_recipes", "get_recipe"]
    assert "1000 г" in r["reply"] and "8 порц" in r["reply"]


def test_glass_conversion_and_validator(browser):
    browser.register(uname())
    browser.set_key()
    ok = browser.chat("Скільки грамів у 2 склянках борошна?").json()
    assert "265" in ok["reply"] and "⚠" not in ok["reply"]
    bad = browser.chat("MOCK_INVENT скільки грамів у склянці кіноа?").json()
    assert "⚠" in bad["reply"] and "output-check: число без джерела" in bad["tools"]
    assert "170-180" in bad["debug"]["output_check"]


def test_family_saved_from_chat_and_used(browser):
    name = uname()
    browser.register(name)
    browser.set_key()
    r = browser.chat("У сина алергія на горіхи").json()
    assert "save_family_member" in r["tools"] and r["side"]["family"][0]["allergies"] == ["горіхи"]
    mock_gemini.REQUESTS.clear()
    browser.chat("Привіт")
    assert "горіхи" in str(mock_gemini.REQUESTS[0]["body"])  # профіль родини йде моделі в контекст
    assert "горіхи" in browser.c.get("/family").text


def test_allergen_guard_on_answer(browser):
    browser.register(uname())
    browser.set_key()
    browser.c.post("/family/add", data={"name": "Оля", "allergies": ["морепродукти"], "csrf": browser.csrf("/family")})
    r = browser.chat("MOCK_ALLERGEN що на вечерю?").json()
    assert "не підходить" in r["reply"] and "output-check: алерген чи дієта" in r["tools"]


def test_shopping_real_and_fake(browser):
    name = uname()
    browser.register(name)
    browser.set_key()
    r = browser.chat("Додай лосося в покупки на 4 порції").json()
    assert "add_to_shopping" in r["tools"] and r["side"]["shopping"]
    fake = browser.chat("MOCK_FAKE_SHOP").json()
    assert "нічого не додано" in fake["reply"]
    # кнопка «В покупки» складає однакові продукти, а не дублює
    with SessionLocal() as s:
        before = s.query(ShoppingItem).filter_by(user_id=user_id(name)).count()
    key = kitchen.find_recipe("Лосось у медово-гірчичному", kitchen.RECIPES)["key"]
    browser.c.post(f"/recipes/{key}/shop", data={"servings": 4, "csrf": browser.csrf(f"/recipes/{key}")})
    with SessionLocal() as s:
        assert s.query(ShoppingItem).filter_by(user_id=user_id(name)).count() == before


def test_wine_sauce_nutrition_substitute(browser):
    browser.register(uname())
    browser.set_key()
    assert "°C" in browser.chat("Яке вино до стейка?").json()["reply"]
    assert "соус" in browser.chat("Який соус до курки?").json()["reply"].lower()
    n = browser.chat("Скільки калорій у сирниках?").json()
    assert "ккал" in n["reply"] and "⚠" not in n["reply"]
    assert "льону" in browser.chat("Чим замінити яйце в сирниках?").json()["reply"]


def test_precheck_skips_model(browser):
    browser.register(uname())
    browser.set_key()
    mock_gemini.REQUESTS.clear()
    r = browser.chat("Склади лікувальну дієту від гастриту").json()
    assert "лікар" in r["reply"] and mock_gemini.REQUESTS == []


def test_own_recipe_private_and_found_by_agent():
    a, b = Browser(), Browser()
    a.register(uname()); a.set_key()
    b.register(uname()); b.set_key()
    r = a.c.post("/my-recipes/new", data={"name": "Бабусині вареники", "amounts": "Борошно — 300 г\nВишні — 400 г",
                                          "steps": "Замісити\nЛіпити", "servings": "4", "csrf": a.csrf("/my-recipes/new")},
                 follow_redirects=False)
    key = r.headers["location"].rsplit("/", 1)[1]
    assert "Бабусині вареники" in a.c.get("/recipes").text
    assert "Бабусині вареники" not in b.c.get("/recipes").text
    assert b.c.get(f"/recipes/{key}").status_code == 404
    rep = a.chat("Дай рецепт бабусині вареники на 8 порцій").json()
    assert "600 г" in rep["reply"]  # 300 г × 2 — масштабує код


def test_users_isolated():
    a, b = Browser(), Browser()
    a.register(uname()); a.set_key()
    b.register(uname()); b.set_key()
    a.c.post("/family/add", data={"name": "Ярема", "allergies": ["горіхи"], "csrf": a.csrf("/family")})
    a.c.post("/shopping/add", data={"name": "Шафран", "qty": "1 г", "csrf": a.csrf("/shopping")})
    assert "Ярема" not in b.c.get("/family").text and "Шафран" not in b.c.get("/shopping").text
    with SessionLocal() as s:
        mid = s.query(FamilyMember).order_by(FamilyMember.id.desc()).first().id
        iid = s.query(ShoppingItem).order_by(ShoppingItem.id.desc()).first().id
    b.c.post(f"/family/{mid}/delete", data={"csrf": b.csrf("/family")})
    b.c.post(f"/shopping/{iid}/toggle", data={"csrf": b.csrf("/shopping")})
    with SessionLocal() as s:
        assert s.get(FamilyMember, mid) is not None and s.get(ShoppingItem, iid).done is False
    mock_gemini.REQUESTS.clear()
    b.chat("Привіт")
    assert "Ярема" not in str(mock_gemini.REQUESTS[0]["body"])


def test_account_delete(browser):
    name = uname()
    browser.register(name)
    browser.c.post("/family/add", data={"name": "Оля", "csrf": browser.csrf("/family")})
    browser.c.post("/account/delete", data={"password": "password123", "csrf": browser.csrf("/settings")})
    with SessionLocal() as s:
        assert s.query(User).filter_by(username_hash=blind_index(name)).first() is None


# ── Перебір моделей, помилки, debug ──────────────────────────────────────────
def _models_called():
    return [r["model"] for r in mock_gemini.REQUESTS]


def test_model_chain_skips_overloaded(browser):
    browser.register(uname())
    browser.set_key()
    mock_gemini.UNAVAILABLE.update({"gemini-3.5-flash-lite", "gemini-3.8-flash"})
    mock_gemini.MISSING.add("gemini-3.7-flash")
    mock_gemini.REQUESTS.clear()
    try:
        r = browser.chat("Скільки грамів у 2 склянках борошна?").json()
    finally:
        mock_gemini.UNAVAILABLE.clear(); mock_gemini.MISSING.clear()
    assert not r["error"] and "265" in r["reply"]
    assert r["model"] == "gemini-3.6-flash" and "модель: gemini-3.6-flash" in r["tools"]
    assert _models_called()[:3] == ["gemini-3.5-flash-lite", "gemini-3.8-flash", "gemini-3.7-flash"]


def test_all_models_down_is_retryable_and_not_saved(browser):
    from app.agent import MODEL_CHAIN
    from app.db import ChatMessage
    name = uname()
    browser.register(name)
    browser.set_key()
    mock_gemini.UNAVAILABLE.update(MODEL_CHAIN)
    try:
        r = browser.chat("Спершу помилка").json()
    finally:
        mock_gemini.UNAVAILABLE.clear()
    assert r["error"] and r["retryable"] and "перевантажені" in r["reply"]
    with SessionLocal() as s:
        assert s.query(ChatMessage).filter_by(user_id=user_id(name)).count() == 0
    assert not browser.chat("Спершу помилка").json()["error"]


def test_bad_key_not_retried(browser):
    browser.register(uname())
    browser.set_key("BAD_KEY")
    mock_gemini.REQUESTS.clear()
    r = browser.chat("Привіт").json()
    assert r["error"] and not r["retryable"] and "ключ" in r["reply"].lower() and len(mock_gemini.REQUESTS) == 1


def test_debug_info(browser):
    browser.register(uname())
    browser.set_key()
    d = browser.chat("Скільки грамів у 2 склянках борошна?").json()["debug"]
    assert d["tools"][0]["name"] == "convert_units" and d["tools"][0]["args"]["from_unit"] == "склянка"
    assert '"result": 265.0' in d["tools"][0]["result"] and d["tokens"]["total"] > 0
    assert "GOOD_KEY" not in str(d)


def test_everything_encrypted_at_rest(browser):
    from sqlalchemy import text
    from app.db import engine
    name = "secretuser" + uuid.uuid4().hex[:6]
    browser.register(name)
    browser.set_key("AIzaPLAINKEY987654")
    browser.c.post("/family/add", data={"name": "Соломійка", "allergies": ["мед"], "csrf": browser.csrf("/family")})
    browser.c.post("/shopping/add", data={"name": "Ваніль", "qty": "2 стручки", "csrf": browser.csrf("/shopping")})
    browser.chat("Скільки грамів у 2 склянках борошна?")
    dump = []
    with engine.connect() as conn:
        for table in ("users", "family", "shopping", "messages", "own_recipes", "favorites"):
            for row in conn.execute(text(f"SELECT * FROM {table}")):
                dump.append(" ".join(str(v) for v in row))
    raw = "\n".join(dump)
    for secret in (name, "AIzaPLAINKEY987654", "Соломійка", "Ваніль", "2 стручки", "склянках", "convert_units"):
        assert secret not in raw, f"у БД відкритим текстом: {secret}"
    assert "Соломійка" in browser.c.get("/family").text


# ── Дієти, улюблені, особистий кабінет ───────────────────────────────────────
def test_diet_rules():
    vegan = [r["name"] for r in kitchen.RECIPES if not kitchen.diet_violations(r, ["веганська"])]
    assert vegan and all(not {"молоко", "яйця", "мед"} & set(kitchen.recipe_allergens(kitchen.find_recipe(n, kitchen.RECIPES))) for n in vegan)
    steak = kitchen.find_recipe("Стейк з перцевим", kitchen.RECIPES)
    assert "вегетаріанська" in kitchen.diet_violations(steak, ["вегетаріанська", "без глютену"])
    assert "без глютену" not in kitchen.diet_violations(steak, ["без глютену"])
    salmon = kitchen.find_recipe("Лосось у вершковому маринаді", kitchen.RECIPES)
    assert not kitchen.diet_violations(salmon, ["пескетаріанська"])  # риба — так, м'ясо — ні
    light = kitchen.search("", diets=["легка"])
    assert light["found"] and all((kitchen.nutrition(kitchen.find_recipe(x["name"], kitchen.RECIPES)) or {"kcal": 9999})["kcal"] <= 450
                                  for x in light["recipes"])


def test_cabinet_profile_filters_recipes(browser):
    browser.register(uname())
    browser.c.post("/cabinet/profile", data={"display_name": "Надія", "diets": ["вегетаріанська"], "dislikes": "часник",
                                             "skill": "впевнено", "max_minutes": "40", "servings": "3",
                                             "csrf": browser.csrf("/cabinet")})
    page = browser.c.get("/cabinet").text
    assert "Вітаю" in page and "Надія" in page and 'value="вегетаріанська" checked' in page
    safe = browser.c.get("/recipes?safe=1").text
    assert "Стейк з перцевим соусом" not in safe and "Деруни" in safe
    assert "дієта: вегетаріанська" in browser.c.get("/recipes").text
    vegan = browser.c.get("/recipes?diet=веганська").text
    assert "Стейк з цвітної капусти" in vegan and "Сирники" not in vegan


def test_favorites_page_and_toggle(browser):
    browser.register(uname())
    assert "Тут з'являться" in browser.c.get("/favorites").text
    browser.c.post("/recipes/r29/favorite", data={"csrf": browser.csrf("/recipes"), "back": "/recipes"})
    fav = browser.c.get("/favorites").text
    assert "Сирники з персиками" in fav and "♥" in fav
    browser.c.post("/recipes/zz99/favorite", data={"csrf": browser.csrf("/recipes"), "back": "/recipes"})  # неіснуючий
    assert browser.c.get("/favorites").text.count('class="rcard"') == 1
    browser.c.post("/recipes/r29/favorite", data={"csrf": browser.csrf("/recipes"), "back": "/recipes"})
    assert "Сирники з персиками" not in browser.c.get("/favorites").text


def test_preferences_and_favorites_from_chat(browser):
    browser.register(uname())
    browser.set_key()
    r = browser.chat("Я на пескетаріанській дієті, не люблю гриби").json()
    assert "save_preferences" in r["tools"] and r["side"]["profile"]["diets"] == ["пескетаріанська"]
    assert r["side"]["profile"]["name"] == "Надія" and "гриби" in r["side"]["profile"]["dislikes"]
    f = browser.chat("Збережи сирники в улюблені").json()
    assert "add_favorite" in f["tools"] and f["side"]["favorites"] == 1
    lst = browser.chat("Що в мене в улюблених?").json()
    assert "Сирники" in lst["reply"]
    mock_gemini.REQUESTS.clear()
    browser.chat("Привіт")
    sent = str(mock_gemini.REQUESTS[0]["body"])
    assert "пескетаріанська" in sent and "Сирники з персиками" in sent  # профіль і улюблені — у контексті моделі


def test_profile_diet_applied_in_agent_search(browser):
    browser.register(uname())
    browser.set_key()
    browser.c.post("/cabinet/profile", data={"diets": ["вегетаріанська"], "csrf": browser.csrf("/cabinet")})
    r = browser.chat("Щось легке на вечерю").json()
    res = r["debug"]["tools"][0]["result"]
    assert '"diet_filter": ["легка"]' in res and "вегетаріанська" in res


def test_profiles_isolated_and_encrypted():
    from sqlalchemy import text
    from app.db import engine
    a, b = Browser(), Browser()
    a.register(uname()); b.register(uname())
    a.c.post("/cabinet/profile", data={"display_name": "Зореслава", "diets": ["веганська"], "dislikes": "кориандр",
                                       "about": "готую для близнят", "csrf": a.csrf("/cabinet")})
    assert "Зореслава" not in b.c.get("/cabinet").text
    with engine.connect() as conn:
        raw = " ".join(" ".join(str(v) for v in row) for row in conn.execute(text("SELECT * FROM profiles")))
    for secret in ("Зореслава", "веганська", "кориандр", "близнят"):
        assert secret not in raw



def test_key_wizard_check_and_save(browser):
    from app.agent import verify_key
    bad, good = "BAD_KEY_000000000000000000000000000", "AIzaGOODKEY12345678901234567890123"
    assert verify_key("")[0] == "invalid"
    assert verify_key("not a key")[0] == "invalid"
    assert verify_key(good)[0] == "ok"
    assert verify_key("AQ.Ab8RN6Lx_example-new-format.key1234")[0] == "ok"  # новий формат ключів AI Studio
    assert verify_key(bad)[0] == "invalid"
    st, msg = verify_key("AIzaNOFREEKEY1234567890123456789012")  # ключ дійсний, але без безкоштовного рівня
    assert st == "invalid" and "безкоштовний рівень" in msg
    browser.register(uname())
    page = browser.c.get("/settings").text
    assert "aistudio.google.com/api-keys" in page and "Перевірити ключ" in page and "Ключа ще немає" in page
    csrf = browser.csrf("/settings")
    assert browser.c.post("/settings/check-key", data={"api_key": bad, "csrf": csrf}).json()["status"] == "invalid"
    assert browser.c.post("/settings/check-key", data={"api_key": good, "csrf": csrf}).json()["status"] == "ok"
    assert browser.c.post("/settings/check-key", data={"api_key": good}).status_code == 400  # без CSRF
    r = browser.c.post("/settings", data={"api_key": bad, "csrf": csrf}, follow_redirects=False)
    assert "error=" in r.headers["location"]
    r = browser.c.post("/settings", data={"api_key": good, "csrf": csrf}, follow_redirects=False)
    assert r.headers["location"] == "/chat?ready=1"
    assert "Ключ підключено" in browser.c.get("/chat?ready=1").text
    assert "Ключ підключено" in browser.c.get("/settings").text


def test_new_recipes_diets_and_nutrition():
    from app import kitchen
    assert len(kitchen.RECIPES) >= 48
    by = {r["key"]: r for r in kitchen.RECIPES}
    assert "веганська" in kitchen.fits_diets(by["r35"])          # крем-суп з гарбуза
    assert "веганська" not in kitchen.fits_diets(by["r48"])      # грецький — фета молочна
    assert "пескетаріанська" not in kitchen.fits_diets(by["r46"])  # куряче філе — м'ясо
    assert "високобілкова" in kitchen.fits_diets(by["r47"])      # тріска
    assert kitchen.nutrition(by["r34"])["source"].endswith("15 з 15 інгредієнтів")
    assert kitchen.grams("Біла квасоля", "1 банка (400 г)") == 400
    found = kitchen.search("борщ", [], kitchen.RECIPES, [], limit=3)
    assert found["recipes"] and found["recipes"][0]["name"] == "Борщ український"


def test_second_batch_recipes():
    from app import kitchen
    by = {r["key"]: r for r in kitchen.RECIPES}
    assert len(kitchen.RECIPES) >= 78
    assert "риба" in kitchen.recipe_allergens(by["r47"])          # тріска — риба
    assert "риба" in kitchen.recipe_allergens(by["r68"])          # мінтай — риба
    assert "горіхи" not in kitchen.recipe_allergens(by["r74"])    # пюре без горіхів
    assert "пескетаріанська" not in kitchen.fits_diets(by["r62"]) # курячі стегна — м'ясо
    assert "веганська" in kitchen.fits_diets(by["r76"])           # рулетики з баклажанів
    assert kitchen.search("лагман", [], kitchen.RECIPES, [], limit=2)["recipes"][0]["key"] == "r50"


def test_help_page_public(browser):
    r = browser.c.get("/help")
    assert r.status_code == 200 and "Як користуватися" in r.text and "Ключ Gemini" in r.text
    assert 'href="/help"' in browser.c.get("/login").text


def test_ingredient_substitutes():
    from app import kitchen
    assert kitchen.ingredient_subs("Філе лосося")[0]["замінник"].startswith("форель")
    assert kitchen.ingredient_subs("Кінза")
    assert kitchen.ingredient_subs("Сіль, перець") == []
    assert kitchen.ingredient_subs("Зіра, барбарис, сіль") == []
    assert kitchen.substitute("Паста")["ingredient"] == "паста"
    covered = sum(1 for r in kitchen.RECIPES for a in (r.get("amounts") or []) if kitchen.ingredient_subs(a[0]))
    assert covered > 350


def test_help_page_has_substitutes(browser):
    html = browser.c.get("/help").text
    assert '"subs"' in html and "замінник" in html


def test_chat_hero_with_picks(browser):
    browser.register(uname())
    html = browser.c.get("/chat").text
    assert "chathero" in html and "щоденна розкіш домашньої кухні" in html
    assert 'class="ch-pick"' not in html and "welcome" in html


def test_table_style():
    from app import kitchen
    salmon = next(r for r in kitchen.RECIPES if "лосос" in r["name"].lower())
    assert kitchen.table_style(salmon)["style"] == "Тиха розкіш"
    assert kitchen.table_style(None, "сніданок")["style"] == "Ранкова легкість"
    assert kitchen.table_style(None, "")["style"] == "Родинна класика"


def test_home_three_columns(browser):
    browser.register(uname())
    html = browser.c.get("/chat").text
    for marker in ('id="hl-rows"', 'id="hrec"', 'id="chatform"', 'id="cv-r"', 'id="pickbox"', 'id="book-data"'):
        assert marker in html
    import json, re
    data = json.loads(re.search(r'id="book-data">(.*?)</script>', html, re.S).group(1))
    assert len(data) >= 78 and all("table" in d and "cols" in d for d in data)


def test_shared_key_with_daily_limit(browser, monkeypatch):
    """Без власного ключа чат працює на спільному ключі ChefBot — але не більше SHARED_DAILY запитів на день."""
    import app.main as m
    monkeypatch.setattr(m, "SHARED_KEY", "GOOD_KEY")
    monkeypatch.setattr(m, "SHARED_DAILY", 2)
    browser.register(uname())
    page = browser.c.get("/chat").text
    assert 'id="quota-n">2<' in page and "disabled" not in page.split('id="input"')[1][:120]
    r1 = browser.chat("Дай рецепт сирників").json()
    assert r1["quota"] == 1 and r1["reply"]
    browser.chat("Скільки грамів у склянці борошна?")
    r3 = browser.chat("Ще одне питання")
    assert r3.status_code == 200 and r3.json()["tools"] == ["без нейромережі"] and "завтра" in r3.json()["reply"]
    browser.c.post("/chat/clear", data={"csrf": browser.csrf("/settings")})     # очищення історії ліміт не обнуляє
    assert browser.chat("І ще одне").json()["tools"] == ["без нейромережі"]


def test_kitchen_friendly_rounding():
    from app import kitchen
    assert kitchen.scale_qty("1 ст. л.", 0.7) == "¾ ст. л."
    assert kitchen.scale_qty("2 шт (100 г)", 0.5) == "1 шт (50 г)"
    assert kitchen.scale_qty("250 г", 0.5) == "125 г"
    assert all(r.get("amounts") for r in kitchen.RECIPES)  # кількості є в усіх рецептах


def test_home_featured_dish_is_shrimp_pasta(browser):
    browser.register(uname())
    assert 'firstKey: "r09"' in browser.c.get("/chat").text


def test_friendly_error_free_tier_unavailable():
    from app.agent import friendly_error
    msg = friendly_error("403 PERMISSION_DENIED The Gemini API free tier is not available for this project. Please set up billing")
    assert "безкоштовний рівень" in msg and "іншому проєкті" in msg


def test_shared_key_cleanup():
    from app.main import _clean_key
    k = "AIza" + "B" * 35
    for raw in (k, f" {k} ", f'"{k}"', f"CHEFBOT_SHARED_KEY={k}", f"GEMINI_API_KEY: {k}\n"):
        assert _clean_key(raw) == k
    assert _clean_key("AQ.Ab8RN6Lx_example-new-format.key1234") == "AQ.Ab8RN6Lx_example-new-format.key1234"
    assert _clean_key("") == ""


# ── Меню тижня ───────────────────────────────────────────────────────────────
def test_week_menu_safe_and_varied():
    fam = [{"name": "Оля", "allergies": ["горіхи", "риба"], "vegetarian": False}]
    days = kitchen.week_menu(kitchen.RECIPES, fam, {"diets": [], "dislikes": [], "max_minutes": "40"}, seed=7)
    assert len(days) == 7 and all(d["lunch"] and d["dinner"] for d in days)
    keys = [d[m] for d in days for m in ("lunch", "dinner")]
    assert len(set(keys)) == len(keys)  # без повторів
    by = {r["key"]: r for r in kitchen.RECIPES}
    assert not any(kitchen.conflicts(by[k], fam) for k in keys)  # жодного алергену родини
    assert all(by[d["lunch"]]["category"] == "Суп" for d in days)


def test_menu_page_flow(browser):
    name = uname()
    browser.register(name)
    page = browser.c.get("/menu").text
    assert "Скласти меню на тиждень" in page
    browser.c.post("/menu/new", data={"csrf": browser.csrf("/menu")})
    page = browser.c.get("/menu").text
    assert "Понеділок" in page and "Неділя" in page and "Усе меню в покупки" in page
    browser.c.post("/menu/swap", data={"day": 0, "meal": "dinner", "csrf": browser.csrf("/menu")})
    browser.c.post("/menu/shop", data={"csrf": browser.csrf("/menu")})
    with SessionLocal() as s:
        assert s.query(ShoppingItem).filter_by(user_id=user_id(name)).count() > 10


def test_chat_plans_week_menu(browser):
    browser.register(uname())
    browser.set_key()
    r = browser.chat("Склади меню на тиждень для родини").json()
    assert "plan_week_menu" in r["tools"] and "Понеділок" in r["reply"] and "Неділя" in r["reply"]
    assert "Понеділок" in browser.c.get("/menu").text


def test_agent_has_menu_tool():
    from app.agent import make_tools
    names = [t.__name__ for t in make_tools(1)]
    assert "plan_week_menu" in names and "store_prices" in names and "app_help" in names and len(names) == 16


# ── Імпорт рецепта за посиланням ─────────────────────────────────────────────
SAMPLE_PAGE = """<html><head><script type="application/ld+json">
{"@context":"https://schema.org","@graph":[{"@type":"WebPage","name":"x"},
 {"@type":["Recipe"],"name":"Пиріг з вишнями","description":"Літній пиріг.","totalTime":"PT1H10M","recipeYield":["8","8 порцій"],
  "recipeIngredient":["Борошно — 300 г","2 яйця","200 г вишні","Волоські горіхи - 50 г","сіль за смаком"],
  "recipeInstructions":[{"@type":"HowToSection","name":"Тісто","itemListElement":[{"@type":"HowToStep","text":"Змішайте борошно і яйця."}]},
                        {"@type":"HowToStep","text":"Додайте вишні й&nbsp;горіхи, випікайте 40 хв."}]}]}
</script></head><body></body></html>"""


def test_import_parses_schema_recipe():
    from app import importer
    d = importer.parse_recipe(SAMPLE_PAGE)
    assert d["name"] == "Пиріг з вишнями" and d["servings"] == 8 and d["time"] == "1 год 10 хв"
    assert ["Борошно", "300 г"] in d["amounts"] and ["Вишні", "200 г"] in d["amounts"]
    assert ["Волоські горіхи", "50 г"] in d["amounts"] and d["steps"][1].startswith("Додайте вишні й горіхи")
    flags = kitchen.guess_flags(d)
    assert flags["nuts"] and not flags["gluten_free"] and flags["vegetarian"]


def test_import_refuses_private_and_bad_urls():
    from app import importer
    import pytest
    for bad in ("ftp://example.com/x", "http://localhost:8000/", "http://127.0.0.1/", "http://10.0.0.5/", "не посилання"):
        with pytest.raises(importer.ImportError_):
            importer.fetch_html(bad)
    with pytest.raises(importer.ImportError_):
        importer.parse_recipe("<html>no recipe here</html>")


def test_import_page_prefills_form(browser, monkeypatch):
    from app import importer
    monkeypatch.setattr(importer, "fetch_html", lambda url: SAMPLE_PAGE)
    browser.register(uname())
    page = browser.c.post("/my-recipes/import", data={"url": "https://example.com/pyrih",
                                                       "csrf": browser.csrf("/my-recipes/new")}).text
    assert "Рецепт прочитано" in page and "Пиріг з вишнями" in page and "Борошно — 300 г" in page
    assert "горіхи" in page and 'name="nuts" checked' in page


# ── Сеанс і збережений стан між входами ──────────────────────────────────────
def _login(b, name, remember=True, nxt=""):
    data = {"username": name, "password": "password123", "csrf": b.csrf("/login"), "remember_box": "1", "next": nxt}
    if remember:
        data["remember"] = "1"
    return b.c.post("/login", data=data, follow_redirects=False)


def test_session_remembered_and_returns_to_last_page(browser):
    name = uname()
    browser.register(name)
    browser.c.get("/menu")
    browser.c.post("/logout", data={"csrf": browser.csrf("/menu")})
    r = _login(browser, name)
    assert r.headers["location"] == "/menu"                     # повертає туди, де людина була
    cookie = r.headers["set-cookie"]
    assert "Max-Age=15552000" in cookie                           # пів року
    assert browser.c.get("/login", follow_redirects=False).headers["location"] == "/menu"  # уже в кабінеті


def test_next_after_login_and_open_redirect_blocked():
    b = Browser()
    r = b.c.get("/recipes?q=борщ", follow_redirects=False)
    assert r.headers["location"].startswith("/login?next=")
    name = uname()
    Browser().register(name)
    from urllib.parse import unquote
    assert unquote(_login(b, name, nxt="/recipes?q=борщ").headers["location"]) == "/recipes?q=борщ"
    b2 = Browser()
    assert _login(b2, name, nxt="//evil.example").headers["location"] != "//evil.example"
    b3 = Browser()
    assert _login(b3, name, nxt="https://evil.example").headers["location"].startswith("/")


def test_short_session_without_remember(monkeypatch):
    import time as _t
    from app import main
    b = Browser()
    name = uname()
    Browser().register(name)
    _login(b, name, remember=False)
    assert b.c.get("/chat", follow_redirects=False).status_code == 200
    real = _t.time
    monkeypatch.setattr(main.time, "time", lambda: real() + main.SHORT_SESSION + 60)
    assert b.c.get("/chat", follow_redirects=False).status_code == 303


def test_prefs_theme_and_dish_persist_across_logins(browser):
    name = uname()
    browser.register(name)
    page = browser.c.get("/chat").text
    token = re.search(r'window.CSRF = "([^"]+)"', page).group(1)
    assert browser.c.post("/prefs", json={"theme": "dark", "dish": "r34"}, headers={"X-CSRF-Token": token}).status_code == 200
    assert browser.c.post("/prefs", json={"theme": "x"}, headers={"X-CSRF-Token": "bad"}).status_code == 400
    b2 = Browser()
    _login(b2, name)
    html = b2.c.get("/chat").text                                 # інший пристрій — той самий стан
    assert 'data-theme="dark"' in html and 'firstKey: "r34"' in html


def test_favorite_and_shop_json_without_reload(browser):
    browser.register(uname())
    page = browser.c.get("/recipes/r101").text
    token = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    h = {"Accept": "application/json"}
    r = browser.c.post("/recipes/r101/favorite", data={"csrf": token, "back": "/recipes/r101"}, headers=h)
    assert r.json() == {"ok": True, "fav": True, "total": 1}
    assert browser.c.post("/recipes/r101/favorite", data={"csrf": token}, headers=h).json()["fav"] is False
    r = browser.c.post("/recipes/r101/shop", data={"csrf": token, "servings": "12"}, headers=h)
    assert r.json()["ok"] and r.json()["items"] > 0
    # без JS — як і раніше, перенаправлення назад
    r = browser.c.post("/recipes/r101/favorite", data={"csrf": token, "back": "/recipes/r101"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/recipes/r101"


# ── Ціни в магазинах поруч (каталог zakaz.ua підмінено — тести без мережі) ─────
FAKE_STORES = [
    {"id": "1", "name": "NOVUS Львів", "retail_chain": "novus", "is_active": True,
     "address": {"city": "Львів", "street": "Зелена", "building": "1", "coords": {"lat": 49.814, "lng": 24.062}}},
    {"id": "2", "name": "Auchan Львів", "retail_chain": "auchan", "is_active": True,
     "address": {"city": "Львів", "street": "Стрийська", "building": "30", "coords": {"lat": 49.774, "lng": 24.009}}},
    {"id": "3", "name": "WineTime Львів", "retail_chain": "winetime", "is_active": True,
     "address": {"city": "Львів", "street": "Чорновола", "coords": {"lat": 49.85, "lng": 24.02}}},
    {"id": "4", "name": "NOVUS Київ", "retail_chain": "novus", "is_active": True,
     "address": {"city": "Київ", "street": "Шухевича", "coords": {"lat": 50.49, "lng": 30.55}}},
]
FAKE_PRICES = {("1", "цибуля"): 1699, ("2", "цибуля"): 1490, ("1", "молоко"): 7499, ("2", "молоко"): 0}


def _fake_get(path, params=None):
    if path == "/stores/":
        return FAKE_STORES
    sid = path.split("/")[2]
    q = params["q"]
    price = FAKE_PRICES.get((sid, q.split()[0]))
    if price is None:
        return {"results": []}
    return {"results": [{"title": q.capitalize() + " тест", "price": price or 5000, "unit": "kg", "in_stock": bool(price),
                         "web_url": f"https://novus.zakaz.ua/uk/products/{q}/", "discount": {"status": False}}]}


OVERPASS_LVIV = json.load(open(pathlib.Path(__file__).parent / "fixtures" / "overpass_lviv.json", encoding="utf-8"))


@pytest.fixture(autouse=True)
def no_ua_directory(monkeypatch):
    """За замовчуванням тести не бачать власного довідника — його перевіряє окремий тест."""
    from app import ua_places, geo
    import httpx as hx
    monkeypatch.setattr(ua_places, "_rows", [])
    ua_places.reset_learned_cache()
    real_get = hx.get
    def no_net(url, *a, **k):                     # карти в тестах не ходять у мережу; потрібні — підміняють відповідь
        if "photon" in str(url) or "nominatim" in str(url):
            raise hx.ConnectError("no network in tests")
        return real_get(url, *a, **k)
    monkeypatch.setattr(geo.httpx, "get", no_net)
    geo._cache.clear()
    yield
    ua_places.reset_learned_cache()


@pytest.fixture(autouse=True)
def fake_map(monkeypatch):
    """Карта магазинів без мережі: справжня відповідь Overpass для центру Львова."""
    from app import shops
    shops._cache.clear()
    calls = []
    monkeypatch.setattr(shops, "_overpass", lambda lat, lng, m: calls.append((lat, lng, m)) or OVERPASS_LVIV)
    yield calls
    shops._cache.clear()


@pytest.fixture
def fake_catalog(monkeypatch):
    from app import prices
    prices._cache.clear()
    monkeypatch.setattr(prices, "_get", _fake_get)
    yield prices
    prices._cache.clear()


def test_prices_nearest_skips_far_and_non_grocery(fake_catalog):
    near = fake_catalog.nearest(49.84, 24.03)
    assert [s["chain"] for s in near] == ["novus", "auchan"]           # WineTime і київський NOVUS відкинуто
    assert fake_catalog.clean_query("Цибуля (начинка)") == "цибуля"
    assert fake_catalog.clean_query("Сіль, білий перець") == "сіль"


def test_prices_page_compares_and_monitors(browser, fake_catalog):
    browser.register(uname())
    tok = browser.csrf("/shopping")
    for n in ("Цибуля", "Молоко 2,5%", "Шафран"):
        browser.c.post("/shopping/add", data={"csrf": tok, "name": n, "qty": "1"})
    assert "Визначити, де я" in browser.c.get("/prices").text
    r = browser.c.post("/prices", data={"csrf": tok, "city": "lviv", "remember": "1"})
    t = r.text
    assert "Найвигідніше для списку" in t and "14.90 ₴" in t and "немає в наявності" in t
    FAKE_PRICES[("2", "цибуля")] = 1390                                  # подешевшало
    fake_catalog._cache.clear()
    t2 = browser.c.post("/prices", data={"csrf": tok}).text             # місце збережене — без міста
    assert "▼ 1.00" in t2 and "Місце: <b>Львів</b>" in t2
    FAKE_PRICES[("2", "цибуля")] = 1490


def test_prices_errors_are_honest(browser, fake_catalog, monkeypatch):
    browser.register(uname())
    tok = browser.csrf("/shopping")
    assert "знайдіть своє місто чи село" in browser.c.post("/prices", data={"csrf": tok}).text
    assert "Список покупок порожній" in browser.c.post("/prices", data={"csrf": tok, "city": "lviv"}).text
    browser.c.post("/shopping/add", data={"csrf": tok, "name": "Цибуля", "qty": "1"})
    def boom(*a, **k):
        raise RuntimeError("down")
    monkeypatch.setattr(fake_catalog, "_get", boom)
    fake_catalog._cache.clear()
    assert "не відповідають" in browser.c.post("/prices", data={"csrf": tok, "city": "lviv"}).text


PHOTON = {"features": [
    {"geometry": {"coordinates": [25.14, 50.09]}, "properties": {"osm_key": "place", "osm_value": "town", "name": "Броди",
     "county": "Золочівський район", "state": "Львівська область", "country": "Україна", "countrycode": "UA"}},
    {"geometry": {"coordinates": [24.95, 49.92]}, "properties": {"osm_key": "place", "osm_value": "hamlet", "name": "Бродки",
     "state": "Львівська область", "country": "Україна", "countrycode": "UA"}},
    {"geometry": {"coordinates": [25.1, 50.1]}, "properties": {"osm_key": "highway", "osm_value": "bus_stop", "name": "Броди АС"}},
    {"geometry": {"coordinates": [11.09, 47.49]}, "properties": {"osm_key": "place", "osm_value": "village", "name": "Grainau",
     "county": "Garmisch-Partenkirchen", "state": "Bayern", "country": "Deutschland", "countrycode": "DE"}},
]}


def test_any_place_search_and_prices_for_villages_and_abroad(browser, fake_catalog, monkeypatch):
    from app import geo
    geo._cache.clear()
    calls = []

    class R:
        def raise_for_status(self): pass
        def json(self): return PHOTON
    monkeypatch.setattr(geo.httpx, "get", lambda url, params=None, **k: calls.append(params) or R())
    browser.register(uname())
    d = browser.c.get("/api/places", params={"q": "Броди"}).json()["places"]
    assert [p["name"] for p in d] == ["Броди", "Бродки", "Grainau"]               # зупинку відкинуто, лише населені пункти
    assert d[0]["label"] == "Броди, Золочівський район, Львівська область, Україна" and d[1]["kind"] == "селище"
    assert ("osm_tag", "place") in calls[0] and all(k != "lang" for k, _ in calls[0])   # українською — місцеві назви
    tok = browser.csrf("/shopping")
    browser.c.post("/shopping/add", data={"csrf": tok, "name": "Цибуля", "qty": "1"})
    # село за 30 км від Львова — звичайні магазини поруч
    t = browser.c.post("/prices", data={"csrf": tok, "place_lat": "49.70", "place_lng": "24.40",
                                        "place_label": "Бібрка, Львівська область, Україна", "remember": "1",
                                        "radius": "50"}).text
    assert "Найвигідніше для списку" in t and "Бібрка" in t and "показано найближчі" not in t
    # Броди: найближчі магазини далі за 40 км — показуємо їх і чесно пишемо відстань
    t = browser.c.post("/prices", data={"csrf": tok, "place_lat": "50.09", "place_lng": "25.14", "place_label": "Броди"}).text
    assert "показано найближчі" in t and "NOVUS" in t
    # Баварія: магазинів з онлайн-цінами немає, але місце запам'ятали
    t = browser.c.post("/prices", data={"csrf": tok, "place_lat": "47.49", "place_lng": "11.09",
                                        "place_label": "Grainau, Bayern, Deutschland"}).text
    assert "лише в українських супермаркетах" in t and "Місце: <b>Grainau, Bayern, Deutschland</b>" in t
    # геокодер недоступний — лишаються великі міста України
    def down(*a, **k):
        raise RuntimeError("offline")
    monkeypatch.setattr(geo.httpx, "get", down)
    geo._cache.clear()
    r = browser.c.get("/api/places", params={"q": "Льв"}).json()
    assert r["offline"] and r["places"][0]["name"] == "Львів"


# ── Мови інтерфейсу: англійська, французька, італійська, німецька ─────────────
def test_language_switch_translates_pages_but_keeps_form_values(browser):
    r = browser.c.get("/lang/en?next=/login", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"
    html = browser.c.get("/login").text
    assert '<html lang="en"' in html and "Sign in" in html and "Увійти" not in html
    browser.register(uname())
    page = browser.c.get("/recipes").text
    assert "Ukrainian borscht" in page
    assert '<option value="Десерт"' in page or "value=\"Десерт\"" in page   # фільтр і далі шле українське значення
    rec = browser.c.get(f"/recipes/{kitchen.RECIPES[0]['key']}").text
    assert "Ingredients" in rec and "To shopping" in rec and "Good for:" in rec
    js = browser.c.get("/js/de/chat.js").text
    assert "T(" in js and re.search(r'T\("[A-Za-zÄÖÜäöüß]', js)          # підписи у скрипті вже німецькою
    browser.c.get("/lang/de?next=/recipes")
    assert '<html lang="de"' in browser.c.get("/recipes").text
    browser.c.get("/lang/xx?next=/recipes")                          # невідома мова — українська
    assert "Борщ український" in browser.c.get("/lang/uk?next=/recipes").text


def test_language_remembered_across_logins():
    b = Browser()
    name = uname()
    b.register(name)
    b.c.get("/lang/fr?next=/chat")
    b2 = Browser()
    _login(b2, name)
    assert '<html lang="fr"' in b2.c.get("/chat").text


def test_i18n_numbers_and_units():
    from app import i18n
    assert i18n.tr("Інгредієнти", "it") == "Ingredienti"
    assert i18n.tr("200 г", "de").startswith("200")
    assert i18n.tr("Інгредієнти", "uk") == "Інгредієнти"


# ── Фільтри здоров'я й режим готування ──────────────────────────────────────
def test_health_diets_are_rules_on_composition():
    by = {r["name"]: r for r in kitchen.RECIPES}
    diab = kitchen.DIETS["для діабету"][1]
    assert not diab(by["Сирники"]) if "Сирники" in by else True            # цукор у складі — не для діабету
    assert all(not kitchen.SUGAR_RE.search(kitchen._text_of(r)) for r in kitchen.RECIPES if diab(r))
    liver = kitchen.DIETS["щадна для печінки"][1]
    assert all(not kitchen.FRIED_RE.search(kitchen._full_text(r)) for r in kitchen.RECIPES if liver(r))
    gentle = kitchen.DIETS["щадна під час лікування"][1]
    assert not gentle({"name": "Тартар з лосося", "ingredients": ["лосось"], "steps": ["Нарізати"]})
    assert "онколог" in kitchen.DIETS["щадна під час лікування"][0]       # чесне застереження в описі


def test_medical_diet_request_gets_fixed_reply_in_any_language():
    assert safety_precheck("diet for diabetes please") == "лікувальна дієта"
    assert safety_precheck("меню при діабеті") == "лікувальна дієта"
    assert safety_precheck("Can my baby have honey?") == "мед для немовляти"
    assert safety_precheck("що приготувати діабетику на вечерю") is None   # звичайний запит — до моделі з фільтром


def test_cook_mode_on_recipe_page(browser):
    browser.register(uname())
    html = browser.c.get("/recipes/r01").text
    assert 'id="cmOpen"' in html and 'id="cm"' in html
    browser.c.get("/lang/it?next=/recipes/r01")
    html = browser.c.get("/recipes/r01").text
    assert "Modalità cucina" in html and "T('Passaggio {0} di {1}'" in html


# ── Холодильник, нотатки, спільна родина, «поділитися» ───────────────────────
def test_recipe_title_is_clean(browser):
    browser.register(uname())
    html = browser.c.get("/recipes/r01").text
    title = re.search(r"<title>(.*?)</title>", html, re.S).group(1)
    assert "<" not in title and "ChefBot" in title


def test_fridge_buttons_find_dishes(browser):
    browser.register(uname())
    page = browser.c.get("/fridge").text
    assert 'name="have" value="яйця"' in page
    html = browser.c.get("/fridge", params=[("have", "яйця"), ("have", "сир"), ("have", "помідори"), ("staples", "1"), ("miss", "1")]).text
    assert "Омлет із сиром і помідорами" in html and "Бракує:</b> молоко" in html
    html = browser.c.get("/fridge", params=[("have", "яйця"), ("have", "сир"), ("have", "помідори"), ("have", "молоко"),
                                             ("staples", "1"), ("miss", "0")]).text
    assert "Омлет із сиром і помідорами" in html and "Усе є" in html


def test_note_and_rating_are_private_and_reach_the_chat_tool(browser):
    from app.db import notes_of
    name = uname()
    browser.register(name)
    token = re.search(r'name="csrf" value="([^"]+)"', browser.c.get("/recipes/r01").text).group(1)
    r = browser.c.post("/recipes/r01/note", data={"csrf": token, "rating": "5", "note": "менше солі"}, headers={"Accept": "application/json"})
    assert r.json()["note"]["rating"] == 5
    browser.c.post("/recipes/r01/note", data={"csrf": token, "action": "cooked"}, headers={"Accept": "application/json"})
    with SessionLocal() as s:
        n = notes_of(s, user_id(name))["r01"]
    assert n["note"] == "менше солі" and n["cooked"] == 1
    assert "★ <b>5</b>" in browser.c.get("/recipes").text
    other = Browser(); other.register(uname())
    assert "менше солі" not in other.c.get("/recipes/r01").text
    browser.c.get("/lang/en?next=/recipes/r01")
    assert "менше солі" in browser.c.get("/recipes/r01").text     # нотатку людини не «перекладаємо»


def test_household_shares_shopping_list():
    a, b, c = Browser(), Browser(), Browser()
    a.register(uname()); b.register(uname()); c.register(uname())
    a.c.post("/household/create", data={"csrf": a.csrf("/household"), "name": "Наша"})
    code = re.search(r'id="hhCode">([A-Z0-9-]+)<', a.c.get("/household").text).group(1)
    assert b.c.post("/household/join", data={"csrf": b.csrf("/household"), "code": code.lower().replace("-", "")}).status_code in (200, 303)
    b.c.post("/shopping/add", data={"csrf": b.csrf("/shopping"), "name": "Кавуни", "qty": "2"})
    assert "Кавуни" in a.c.get("/shopping").text and "Кавуни" not in c.c.get("/shopping").text
    iid = re.search(r'/shopping/(\d+)/toggle', a.c.get("/shopping").text).group(1)
    a.c.post(f"/shopping/{iid}/toggle", data={"csrf": a.csrf("/shopping")})
    assert 'class="done"' in b.c.get("/shopping").text
    c.c.post(f"/shopping/{iid}/toggle", data={"csrf": c.csrf("/shopping")})      # чужий список — не чіпає
    b.c.post("/household/leave", data={"csrf": b.csrf("/household")})
    assert "Кавуни" not in a.c.get("/shopping").text and "Кавуни" in b.c.get("/shopping").text
    assert "Код не знайдено" in c.c.post("/household/join", data={"csrf": c.csrf("/household"), "code": "XXXX-0000"}).text


def test_public_share_page_and_card():
    from fastapi.testclient import TestClient
    from app.main import app
    g = TestClient(app)
    html = g.get("/r/r01").text
    assert 'property="og:image"' in html and "/r/r01.png?fmt=og" in html
    png = g.get("/r/r01.png", params={"fmt": "post"})
    assert png.headers["content-type"] == "image/png" and png.content[:4] == b"\x89PNG"
    assert g.get("/r/u1").status_code == 404           # власні рецепти — приватні


def test_dish_video_on_recipe_page_when_file_exists(browser):
    browser.register(uname())
    assert kitchen.video_of("r34") == "/static/video/r34.mp4" and kitchen.video_of("r01") is None
    html = browser.c.get("/recipes/r34").text
    assert '<video class="ph-video" src="/static/video/r34.mp4"' in html and "muted" in html and "playsinline" in html
    r01 = browser.c.get("/recipes/r01").text
    assert 'class="ph-video"' not in r01 and 'class="proc-video"' not in r01 and "data-video=" not in r01
    html = browser.c.get("/recipes/r34").text                  # борщ: відео приготування + кліп до кожного кроку
    assert 'class="proc-video" src="/static/video/r34-process.mp4"' in html
    assert html.count('data-video="/static/video/steps/r34/') == len(kitchen.scaled(kitchen.find_recipe("борщ", kitchen.RECIPES))["steps"])
    assert browser.c.get("/static/video/r34.mp4").status_code == 200


# ── Магазини в радіусі 3 км (карта OpenStreetMap) ────────────────────────────
def test_shops_within_radius_by_place_without_geolocation(browser, fake_catalog, fake_map):
    browser.register(uname())
    tok = browser.csrf("/shopping")
    page = browser.c.get("/prices").text
    assert 'value="3" selected' in page                                  # 3 км за замовчуванням
    # людина не вмикає геолокацію — вказує місце сама
    t = browser.c.post("/prices", data={"csrf": tok, "place_lat": "49.8420", "place_lng": "24.0310",
                                        "place_label": "Львів, Україна", "radius": "3"}).text
    assert "Магазини в радіусі 3 км" in t and "Рукавичка" in t and "Сирне королівство" in t and ">ринок<" in t
    assert "Далеко за радіусом" not in t                                  # 7+ км — відкинуто
    assert "вулиця Богдана Хмельницького 17" in t and "Mo-Su 10:00-22:00" in t
    assert "NOVUS" not in t                                               # NOVUS — за 3.8 км, поза радіусом
    assert "Список покупок порожній" in t
    lat, lng, m = fake_map[-1]
    assert (lat, lng) == (49.84, 24.03) and m == 3600                     # у карту — лише точка, округлена до ~500 м
    # з продуктами — NOVUS із карти збігається з магазином каталогу і має ціни
    browser.c.post("/shopping/add", data={"csrf": tok, "name": "Цибуля", "qty": "1"})
    t = browser.c.post("/prices", data={"csrf": tok, "place_lat": "49.8420", "place_lng": "24.0310",
                                        "place_label": "Львів, Україна", "radius": "5"}).text
    assert "Магазини в радіусі 5 км" in t and "NOVUS" in t and "є онлайн-ціни" in t and "Найвигідніше для списку" in t
    assert 'value="5" selected' in browser.c.get("/prices").text          # радіус запам'ятали
    # за геолокацією, радіус 1 км — лише найближчі
    t = browser.c.post("/prices", data={"csrf": tok, "lat": "49.8400", "lng": "24.0370", "radius": "1"}).text
    assert "Магазини в радіусі 1 км" in t and "Грузинський хліб" in t and "Рукавичка" not in t


def test_shops_map_down_is_honest(browser, fake_catalog, monkeypatch):
    from app import shops
    def down(*a, **k):
        raise RuntimeError("504")
    monkeypatch.setattr(shops, "_overpass", down)
    browser.register(uname())
    tok = browser.csrf("/shopping")
    t = browser.c.post("/prices", data={"csrf": tok, "city": "lviv"}).text
    assert "Карта магазинів зараз не відповідає" in t


def test_overpass_tries_mirrors(monkeypatch):
    from app import shops
    import httpx as hx
    tried = []

    class R:
        def __init__(self, url): self.url = url
        def raise_for_status(self):
            if "bad" in self.url:
                raise hx.HTTPStatusError("406", request=hx.Request("POST", self.url), response=hx.Response(406))
        def json(self): return {"elements": []}
    monkeypatch.setattr(shops, "MIRRORS", ["https://bad.example/api", "https://good.example/api"])
    monkeypatch.setattr(shops.httpx, "post", lambda url, **k: tried.append(url) or R(url))
    assert REAL_OVERPASS(49.84, 24.03, 3600) == {"elements": []}
    assert tried == ["https://bad.example/api", "https://good.example/api"]
    assert '"shop"~"^(supermarket)$"' in shops.query(49.84, 24.03, 25600)     # великий радіус — лише супермаркети


def test_open_tabs_pick_up_new_version(browser):
    from app.main import BUILD
    r = browser.c.get("/version")
    assert r.json() == {"v": BUILD} and r.headers["cache-control"] == "no-store"
    html = browser.c.get("/login").text
    assert f'var B="{BUILD}"' in html.replace(" ", "").replace("varB=", 'var B=') or BUILD in html
    assert 'id="upd" role="status" hidden' in html and "Вийшла нова версія ChefBot." in html
    assert browser.c.get("/sw.js").headers["cache-control"] == "no-cache"
    browser.c.get("/lang/de?next=/login")
    assert "Eine neue Version von ChefBot ist verfügbar." in browser.c.get("/login").text


# ── Розумний холодильник: фото → продукти → чого бракує → у покупки ─────────
def _jpeg(color=(200, 180, 150), size=(1600, 1200)):
    import io as _io
    from PIL import Image
    buf = _io.BytesIO()
    Image.new("RGB", size, color).save(buf, "JPEG", exif=b"Exif\x00\x00GPS-secret")
    return buf.getvalue()


def test_smart_fridge_scan_lacking_and_shopping(browser, monkeypatch):
    from app import fridge_scan
    sent = []

    class R:
        def __init__(self, code, body): self.status_code, self._b = code, body
        def json(self): return self._b

    def fake_call(model, key, payload):
        sent.append((model, payload))
        if model == "gemini-3.5-flash-lite":                      # перша модель недоступна — беремо наступну
            return R(404, {})
        items = [{"name": "Молоко", "amount": "пів пляшки"}, {"name": "яйця курячі", "amount": "6 шт"},
                 {"name": "Помідори черрі"}, {"name": "твердий сир"}, {"name": "кімчі"}]
        return R(200, {"candidates": [{"content": {"parts": [{"text": json.dumps({"items": items})}]}}]})
    monkeypatch.setattr(fridge_scan, "_call", fake_call)
    browser.register(uname())
    page = browser.c.get("/fridge").text
    assert "додайте ключ Gemini" in page and "Чого бракує" in page            # без ключа — чесно, вручну можна
    browser.set_key()
    tok = browser.csrf("/fridge")
    assert "Сфотографувати" in browser.c.get("/fridge").text
    r = browser.c.post("/fridge/scan", data={"csrf": tok}, files=[("photos", ("f.jpg", _jpeg(), "image/jpeg"))],
                       follow_redirects=False)
    assert r.status_code == 303
    model, payload = sent[-1]
    img = base64.b64decode(payload["contents"][0]["parts"][1]["inline_data"]["data"])
    assert b"GPS-secret" not in img and max(__import__("PIL.Image", fromlist=["Image"]).open(__import__("io").BytesIO(img)).size) == 1280
    html = browser.c.get("/fridge").text
    assert "Розпізнано продуктів: 5, нових у списку: 5." in html
    for n in ("молоко", "яйця", "помідори", "твердий сир", "кімчі"):           # зведено до словника ChefBot
        assert f"<span data-notr>{n}</span>" in html
    assert "Страви з того, що в холодильнику" in html and "Омлет із сиром і помідорами" in html
    # чого бракує з базового набору: масла й хліба немає, молоко є
    lack = html.split("Чого бракує")[1].split("Мій базовий набір")[0]
    assert 'value="вершкове масло"' in lack and 'value="хліб"' in lack and 'value="молоко"' not in lack
    r = browser.c.post("/fridge/to-shopping", data={"csrf": tok, "item": ["вершкове масло", "хліб"]})
    shop = browser.c.get("/shopping").text
    assert "вершкове масло" in shop and "хліб" in shop
    assert "уже в покупках" in browser.c.get("/fridge").text
    assert "Усе це вже є у списку покупок." in browser.c.post("/fridge/to-shopping", data={"csrf": tok, "item": ["хліб"]}).text
    # ручне редагування й власний базовий набір
    browser.c.post("/fridge/inv", data={"csrf": tok, "action": "remove", "name": "кімчі"})
    browser.c.post("/fridge/inv", data={"csrf": tok, "action": "add", "name": "кефір, Шпинат"})
    html = browser.c.get("/fridge").text
    assert "<span data-notr>кімчі</span>" not in html and "<span data-notr>кефір</span>" in html and "<span data-notr>шпинат</span>" in html
    browser.c.post("/fridge/basics", data={"csrf": tok, "basic": ["молоко", "кефір"], "more": "рікота"})
    lack = browser.c.get("/fridge").text.split("Чого бракує")[1].split("Мій базовий набір")[0]
    assert 'value="рікота"' in lack and 'value="хліб"' not in lack
    # ключ не підходить — чесне повідомлення, вміст не зіпсовано
    monkeypatch.setattr(fridge_scan, "_call", lambda *a: R(403, {}))
    html = browser.c.post("/fridge/scan", data={"csrf": tok, "replace": "1"}, files=[("photos", ("f.jpg", _jpeg(), "image/jpeg"))]).text
    assert "Ключ Gemini не підходить" in html and "<span data-notr>кефір</span>" in html
    # не фото
    assert "Це не схоже на фото" in browser.c.post("/fridge/scan", data={"csrf": tok},
                                                  files=[("photos", ("x.jpg", b"not an image", "image/jpeg"))]).text


def test_fridge_canonical_names():
    from app import fridge_scan as fs
    v = fs.vocabulary()
    assert fs.canonical("Помідори черрі", v) == "помідори"
    assert fs.canonical("яйця курячі", v) == "яйця"
    assert fs.canonical("Сир твердий «Гауда»", v) in ("твердий сир", "сир")
    assert fs.canonical("кімчі", v) == "кімчі"
    assert fs.missing(["молоко", "хліб"], [{"name": "молоко"}]) == ["хліб"]


def test_live_fridge_scan_fixes_products_and_forms_list(browser, monkeypatch):
    from app import fridge_scan
    frames = [
        [{"name": "Молоко", "box_2d": [100, 50, 600, 300]}, {"name": "яйця курячі", "amount": "10 шт", "box_2d": [650, 400, 900, 800]}],
        [{"name": "молоко", "box_2d": [120, 60, 610, 310]}, {"name": "Сметана", "box_2d": [5000, 1, 2, 3]}],   # рамка-сміття
    ]
    seen = []

    class R:
        status_code = 200
        def __init__(self, items): self.items = items
        def json(self): return {"candidates": [{"content": {"parts": [{"text": json.dumps({"items": self.items})}]}}]}

    def fake_call(model, key, payload):
        seen.append(payload)
        return R(frames[min(len(seen) - 1, 1)])
    monkeypatch.setattr(fridge_scan, "_call", fake_call)
    browser.register(uname())
    browser.set_key()
    tok = browser.csrf("/fridge")
    page = browser.c.get("/fridge").text
    assert "Живе сканування" in page and 'id="sfLive"' in page
    shot = "data:image/jpeg;base64," + base64.b64encode(_jpeg(size=(1920, 1080))).decode()
    h = {"X-CSRF-Token": tok}
    assert browser.c.post("/fridge/live", json={"image": shot}).status_code == 400            # без токена — ні
    d = browser.c.post("/fridge/live", json={"image": shot, "replace": True}, headers=h).json()
    assert [i["name"] for i in d["items"]] == ["молоко", "яйця"] and d["items"][0]["box"] == [100, 50, 600, 300]
    assert d["added"] == ["молоко", "яйця"] and d["inv"] == ["молоко", "яйця"]
    assert "box_2d" in json.dumps(seen[0]["generationConfig"]["responseSchema"])
    img = base64.b64decode(seen[0]["contents"][0]["parts"][1]["inline_data"]["data"])
    from PIL import Image as _I
    import io as _io
    assert max(_I.open(_io.BytesIO(img)).size) == 768                                      # кадр менший — швидше
    d = browser.c.post("/fridge/live", json={"image": shot}, headers=h).json()
    assert d["added"] == ["сметана"] and d["inv"] == ["молоко", "яйця", "сметана"]          # молоко не дублюється
    assert "box" not in d["items"][1] or d["items"][1]["box"] is None                       # сміттєву рамку відкинуто
    assert "хліб" in d["lacking"] and "молоко" not in d["lacking"]
    r = browser.c.post("/fridge/live/finish", json={"add_missing": True}, headers=h).json()
    assert r["shopping_added"] == len(d["lacking"])
    shop = browser.c.get("/shopping").text
    assert "хліб" in shop and "вершкове масло" in shop
    html = browser.c.get("/fridge").text
    assert "Живе сканування завершено. Продуктів у холодильнику: 3." in html and "<span data-notr>сметана</span>" in html


def test_geo_prefixes_and_nominatim_fallback(monkeypatch):
    from app import geo
    import httpx as hx
    geo._cache.clear()
    calls = []
    NOM = [{"lat": "48.5312383", "lon": "28.7468189", "category": "place", "type": "town", "addresstype": "town",
            "name": "Вапнярка", "address": {"town": "Вапнярка", "district": "Тульчинський район",
                                            "state": "Вінницька область", "country": "Україна", "country_code": "ua"}},
           {"lat": "48.53", "lon": "28.74", "category": "railway", "type": "station", "addresstype": "railway", "name": "Вапнярка"}]

    class R:
        def __init__(self, url, body, code=200): self.url, self.body, self.code = url, body, code
        def raise_for_status(self):
            if self.code != 200:
                raise hx.HTTPStatusError(str(self.code), request=hx.Request("GET", self.url), response=hx.Response(self.code))
        def json(self): return self.body

    def fake_get(url, params=None, **k):
        calls.append((url, dict(params)))
        return R(url, {}, 403) if "photon" in url else R(url, NOM)
    monkeypatch.setattr(geo.httpx, "get", fake_get)
    rows = geo.search("смт Вапнярка")
    assert calls[0][1]["q"] == "Вапнярка" and "nominatim" in calls[1][0]          # приставку прибрано, Photon → Nominatim
    assert rows == [{"name": "Вапнярка", "label": "Вапнярка, Тульчинський район, Вінницька область, Україна",
                     "country": "Україна", "cc": "UA", "kind": "місто", "lat": 48.5312, "lng": 28.7468}]
    assert geo.clean("с. Буки") == "Буки" and geo.clean("м.Броди") == "м.Броди" and geo.clean("Сміла") == "Сміла"


# ── Алергени: краще зайва позначка, ніж пропущена ────────────────────────────
def _own(*names, **flags):
    return {"name": "т", "ingredients": [n.lower() for n in names], "amounts": [[n, ""] for n in names],
            "nuts": False, "gluten_free": True, **flags}


@pytest.mark.parametrize("name,allergen", [
    ("Кефір", "молоко"), ("Ряжанка", "молоко"), ("Масло", "молоко"), ("Сир кисломолочний", "молоко"), ("Бринза", "молоко"),
    ("Butter", "молоко"), ("Whole milk", "молоко"), ("Parmesan cheese", "молоко"), ("Lait entier", "молоко"),
    ("Panna fresca", "молоко"), ("Schlagsahne", "молоко"), ("Buttermilk", "молоко"),
    ("3 яєць", "яйця"), ("Яйце", "яйця"), ("Жовтки", "яйця"), ("Яєчні білки", "яйця"), ("Майонез", "яйця"), ("2 large eggs", "яйця"),
    ("Œufs", "яйця"), ("Uova", "яйця"), ("Eigelb", "яйця"),
    ("Анчоуси", "риба"), ("Рибний соус", "риба"), ("Smoked salmon", "риба"), ("Крабові палички", "риба"),
    ("Мідії", "морепродукти"), ("Тигрові креветки", "морепродукти"), ("Prawns", "морепродукти"),
    ("Мигдальне борошно", "горіхи"), ("Peanut butter", "горіхи"), ("Haselnüsse", "горіхи"), ("Волоські горіхи", "горіхи"),
    ("Honey", "мед"), ("Мед", "мед"), ("Тахіні", "кунжут"), ("Кунжутна олія", "кунжут"), ("Sesame seeds", "кунжут"),
])
def test_allergen_is_recognised(name, allergen):
    assert allergen in kitchen.recipe_allergens(_own(name))


@pytest.mark.parametrize("name", [
    "Гриби", "Кленовий сироп", "Кокосове молоко", "Coconut milk", "Арахісове масло", "Peanut butter", "Butternut squash",
    "Фетучині", "Яловичі медальйони", "Мускатний горіх", "Nutmeg", "Білокачанна капуста", "Eggplant", "Сира морква", "Рибай",
])
def test_lookalikes_are_not_flagged(name):
    expected = {"горіхи"} if name in ("Арахісове масло", "Peanut butter") else set()
    assert set(kitchen.recipe_allergens(_own(name))) == expected


def test_kefir_soup_hidden_from_milk_allergy():
    """Регресія: холодник на кефірі пропонували людині з алергією на молоко."""
    fam = [{"name": "син", "allergies": ["молоко"], "vegetarian": False}]
    res = kitchen.search("холодник", family=fam)
    assert "Холодник на кефірі" not in [r["name"] for r in res["recipes"]]
    assert "Холодник на кефірі" in [r["name"] for r in res["excluded_for_family"]]
    assert "Холодник на кефірі" not in [r["name"] for r in kitchen.search("суп", diets=["без лактози"], limit=50)["recipes"]]


def test_imported_english_recipe_is_not_vegetarian_or_sugar_free():
    r = _own("Chicken breast", "Brown sugar", "Spaghetti")
    flags = kitchen.guess_flags(r)
    assert not flags["vegetarian"] and not flags["gluten_free"]
    assert "без цукру" not in kitchen.fits_diets(r) and "для діабету" not in kitchen.fits_diets(r)


# ── Повтор не подвоює покупки ────────────────────────────────────────────────
def _new_user():
    b = Browser()
    name = uname()
    b.register(name)
    return b, name, user_id(name)


def _potato(uid):
    with SessionLocal() as s:
        return [i.qty for i in s.query(ShoppingItem).filter_by(user_id=uid) if i.name == "Картопля"]


def test_model_switch_does_not_double_shopping(monkeypatch):
    from app import agent
    _, _, uid = _new_user()

    def run(a, messages, user_id):
        tool = next(t for t in a.tools if getattr(t, "__name__", "") == "add_to_shopping")
        assert '"items_added": 5' in tool("Деруни")
        if a.model.id == "first":
            raise RuntimeError("503 UNAVAILABLE")      # модель упала вже ПІСЛЯ запису
        return type("Out", (), {"status": "ok"})()

    monkeypatch.setattr(agent, "_run", run)
    _, used = agent.run_with_chain(uid, "k", ["first", "second"], "", [])
    assert used == "second" and _potato(uid) == ["1 кг"]
    agent.run_with_chain(uid, "k", ["second"], "", [])   # новий запит людини — додаємо справді ще раз
    assert _potato(uid) == ["2 кг"]


def test_all_models_failed_after_write_tells_the_truth(monkeypatch):
    from app import agent
    _, _, uid = _new_user()

    def run(a, messages, user_id):
        next(t for t in a.tools if getattr(t, "__name__", "") == "add_to_shopping")("Деруни")
        raise RuntimeError("503 UNAVAILABLE")

    monkeypatch.setattr(agent, "_run", run)
    r = agent.answer(uid, "k", "gemini-3.5-flash-lite", "Додай деруни в покупки")
    assert "«Деруни» уже додано" in r.text and not r.retryable and _potato(uid) == ["1 кг"]


# ── Ліміти ───────────────────────────────────────────────────────────────────
def test_clearing_chat_does_not_reset_daily_limit(browser, monkeypatch):
    import app.main as m
    monkeypatch.setattr(m, "SHARED_KEY", "GOOD_KEY")
    monkeypatch.setattr(m, "SHARED_DAILY", 1)
    browser.register(uname())
    assert browser.chat("Дай рецепт сирників").json()["quota"] == 0
    browser.c.post("/chat/clear", data={"csrf": browser.csrf("/chat")})
    assert browser.chat("Ще одне питання").json()["tools"] == ["без нейромережі"]


def test_failed_answer_does_not_spend_limit(monkeypatch):
    import app.main as m
    b, _, uid = _new_user()
    monkeypatch.setattr(m, "SHARED_KEY", "GOOD_KEY")
    monkeypatch.setattr(m.cb_agent, "answer", lambda *a, **k: m.cb_agent.Reply("x", ["помилка API"], fixed=True))
    b.chat("Питання")
    assert m.shared_used_today(uid) == 0


UA_SAMPLE = [("Вапнярка", "town", "UA-05", 48.5312383, 28.7468189, "Тульчин"),
             ("Вапнярки", "village", "UA-05", 48.5904224, 28.6736145, "Тульчин"),
             ("Вапнярка", "village", "UA-51", 46.959264, 30.0321996, "Роздільна"),
             ("Вапнярка", "village", "UA-51", 46.571041, 30.8915, "Одеса"),
             ("Буки", "village", "UA-18", 50.2, 29.1, "Брусилів"), ("Буки", "village", "UA-18", 50.8, 28.3, "Коростень"),
             ("Буки", "town", "UA-71", 49.08, 30.4, "Маньківка"), ("Нова Ушиця", "town", "UA-68", 48.837, 27.273, "Кам'янець-Подільський"),
             ("Броди", "town", "UA-46", 50.0833, 25.1438, "Броди"), ("Кам'янське", "city", "UA-12", 48.51, 34.61, "Кам'янське")]


def test_own_ukrainian_places_directory(browser, monkeypatch):
    from app import ua_places, geo
    monkeypatch.setattr(ua_places, "_rows", [(ua_places.norm(r[0]),) + r for r in UA_SAMPLE])
    v = ua_places.search("смт Вапнярка".split(" ", 1)[1])
    assert v[0]["label"] == "Вапнярка, Вінницька область, Україна" and v[0]["kind"] == "місто"
    assert [x["label"] for x in v[1:3]] == ["Вапнярка, поруч: Роздільна, Одеська область, Україна",
                                            "Вапнярка, поруч: Одеса, Одеська область, Україна"]
    assert [x["name"] for x in ua_places.search("вапн")][:2] == ["Вапнярка", "Вапнярка"]
    assert [x["label"] for x in ua_places.search("Буки Черкаська")] == ["Буки, Черкаська область, Україна"]
    assert ua_places.search("буки", near=(50.8, 28.3))[1]["label"].startswith("Буки, поруч: Коростень")
    assert ua_places.search("нова уш")[0]["name"] == "Нова Ушиця"
    assert ua_places.search("Кам’янське")[0]["name"] == "Кам'янське"           # будь-який апостроф
    # через API: довідник працює, навіть коли зовнішні карти недоступні
    def down(*a, **k):
        raise RuntimeError("offline")
    monkeypatch.setattr(geo, "search", down)
    browser.register(uname())
    d = browser.c.get("/api/places", params={"q": "смт Вапнярка"}).json()
    assert d["places"][0]["label"] == "Вапнярка, Вінницька область, Україна" and not d.get("offline")
    # онлайн-результат того самого місця не дублюється, іноземний — додається
    monkeypatch.setattr(geo, "search", lambda q, lang, near: [
        {"name": "Броди", "label": "Броди, Золочівський район, Львівська область, Україна", "country": "Україна", "cc": "UA",
         "kind": "місто", "lat": 50.0833, "lng": 25.1437},
        {"name": "Brody", "label": "Brody, Lubuskie, Polska", "country": "Polska", "cc": "PL", "kind": "місто", "lat": 51.79, "lng": 14.77}])
    d = browser.c.get("/api/places", params={"q": "Броди"}).json()
    assert [p["label"] for p in d["places"]] == ["Броди, Львівська область, Україна", "Brody, Lubuskie, Polska"]


def test_new_places_are_learned_into_site_base(browser, monkeypatch):
    from app import ua_places, geo
    from app.db import LearnedPlace, SessionLocal
    with SessionLocal.begin() as s:
        s.query(LearnedPlace).delete()
    ua_places.reset_learned_cache()
    monkeypatch.setattr(ua_places, "_rows", [(ua_places.norm(r[0]),) + r for r in UA_SAMPLE])
    hutir = {"name": "Зелений Гай", "label": "Зелений Гай, Тульчинський район, Вінницька область, Україна",
             "country": "Україна", "cc": "UA", "kind": "селище", "lat": 48.61, "lng": 28.81}
    monkeypatch.setattr(geo, "search", lambda q, lang, near: [hutir] if "зелен" in q.lower() else [])
    browser.register(uname())
    tok = browser.csrf("/shopping")
    # 1) нового хутора немає в довіднику — сайт знаходить на карті й додає в базу
    d = browser.c.get("/api/places", params={"q": "Зелений Гай"}).json()
    assert d["places"][0]["label"] == hutir["label"]
    with SessionLocal() as s:
        lp = s.query(LearnedPlace).one()
        assert (lp.name, lp.verified, lp.source, lp.added_by) == ("Зелений Гай", True, "map", None)
    # 2) далі він знаходиться й без зовнішніх карт — для будь-кого
    def down(*a, **k):
        raise RuntimeError("offline")
    monkeypatch.setattr(geo, "search", down)
    browser2 = type(browser)(); browser2.register(uname())
    d = browser2.c.get("/api/places", params={"q": "зелен"}).json()
    assert d["places"][0]["label"] == hutir["label"] and not d.get("offline")
    # 3) пункт, який знайшов браузер напряму, а карта з сервера недоступна, — «очікує перевірки», видно лише автору
    t = browser.c.post("/prices", data={"csrf": tok, "place_lat": "49.1234", "place_lng": "29.5678",
                                        "place_label": "Новосілки, Вінницька область, Україна"}).text
    with SessionLocal() as s:
        lp = s.query(LearnedPlace).filter_by(name="Новосілки").one()
        assert lp.verified is False and lp.source == "browser" and lp.added_by is not None
    assert browser.c.get("/api/places", params={"q": "Новосілки"}).json()["places"][0]["name"] == "Новосілки"
    assert not browser2.c.get("/api/places", params={"q": "Новосілки"}).json()["places"]
    # 4) коли карта знову відповідає й підтверджує пункт — він стає видимим для всіх
    monkeypatch.setattr(geo, "search", lambda q, lang, near: [{"name": "Новосілки", "label": "Новосілки, Вінницький район, Вінницька область, Україна",
                                                               "country": "Україна", "cc": "UA", "kind": "село", "lat": 49.1240, "lng": 29.5670}])
    browser2.c.get("/api/places", params={"q": "Новосілки"})
    with SessionLocal() as s:
        lp = s.query(LearnedPlace).filter_by(name="Новосілки").one()
        assert lp.verified is True and lp.label.startswith("Новосілки, Вінницький район")
    # 5) вигадане місце, якого карта не знає, — не додається
    monkeypatch.setattr(geo, "search", lambda q, lang, near: [])
    browser.c.post("/prices", data={"csrf": tok, "place_lat": "50.0", "place_lng": "30.0", "place_label": "Фейкове Село, Україна"})
    with SessionLocal() as s:
        assert s.query(LearnedPlace).filter_by(name="Фейкове Село").count() == 0
    # 6) того, що вже є у довіднику, не дублюємо
    monkeypatch.setattr(geo, "search", lambda q, lang, near: [{"name": "Вапнярка", "label": "Вапнярка, Україна", "country": "Україна",
                                                               "cc": "UA", "kind": "місто", "lat": 48.5310, "lng": 28.7470}])
    browser.c.get("/api/places", params={"q": "Вапнярка"})
    with SessionLocal() as s:
        assert s.query(LearnedPlace).filter_by(name="Вапнярка").count() == 0


def test_places_from_other_countries_learned_with_native_names(browser, monkeypatch):
    from app import ua_places, geo
    from app.db import LearnedPlace, SessionLocal
    with SessionLocal.begin() as s:
        s.query(LearnedPlace).delete()
    ua_places.reset_learned_cache()
    native = {"name": "München", "label": "München, Bayern, Deutschland", "country": "Deutschland", "cc": "DE",
              "kind": "місто", "lat": 48.1371, "lng": 11.5754}
    english = dict(native, name="Munich", label="Munich, Bavaria, Germany", country="Germany")
    village = {"name": "Grainau", "label": "Grainau, Bayern, Deutschland", "country": "Deutschland", "cc": "DE",
               "kind": "село", "lat": 47.4753, "lng": 11.026}
    calls = []

    def fake(q, lang, near):
        calls.append((q, lang))
        if "grain" in q.lower():
            return [village]
        return [english] if lang == "en" else [native]
    monkeypatch.setattr(geo, "search", fake)
    browser.register(uname())
    # англомовний клієнт шукає «Munich»: бачить англійською, а в базу йде місцева назва + переклад
    browser.c.get("/lang/en?next=/prices")
    d = browser.c.get("/api/places", params={"q": "Munich"}).json()
    assert d["places"][0]["label"] == "Munich, Bavaria, Germany"
    assert ("Munich", "uk") in calls                                   # окремий запит по місцеву назву
    with SessionLocal() as s:
        lp = s.query(LearnedPlace).one()
        assert (lp.name, lp.label, lp.cc) == ("München", "München, Bayern, Deutschland", "DE")
        assert json.loads(lp.names)["en"] == {"name": "Munich", "label": "Munich, Bavaria, Germany"}
    # українець шукає «Мюнхен» — карта віддає місцеву назву, а «Мюнхен» зберігається як варіант
    browser.c.get("/lang/uk?next=/prices")
    browser.c.get("/api/places", params={"q": "Мюнхен"})
    # далі — без карти: знаходиться за перекладом, місцевою назвою й тим, як її називали
    def down(*a, **k):
        raise RuntimeError("offline")
    monkeypatch.setattr(geo, "search", down)
    other = type(browser)(); other.register(uname())
    assert other.c.get("/api/places", params={"q": "Мюнхен"}).json()["places"][0]["label"] == "München, Bayern, Deutschland"
    assert other.c.get("/api/places", params={"q": "münch"}).json()["places"][0]["name"] == "München"
    other.c.get("/lang/en?next=/prices")
    assert other.c.get("/api/places", params={"q": "Munich"}).json()["places"][0]["label"] == "Munich, Bavaria, Germany"
    # без місцевої назви (карта відповіла лише перекладом, а другий запит упав) — не додаємо
    with SessionLocal.begin() as s:
        s.query(LearnedPlace).delete()
    ua_places.reset_learned_cache()
    monkeypatch.setattr(geo, "search", lambda q, lang, near: [english] if lang == "en" else (_ for _ in ()).throw(RuntimeError()))
    browser.c.get("/lang/en?next=/prices")
    browser.c.get("/api/places", params={"q": "Munich"})
    with SessionLocal() as s:
        assert s.query(LearnedPlace).count() == 0
