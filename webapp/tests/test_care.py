"""Відновлення пароля, ліміти, відповіді без нейромережі, підтримка, журнал збоїв і технічний стан."""
import re
import uuid

import pytest

from app import assist, faq, kitchen, ops
from app.db import Counter, ErrorLog, SessionLocal, SupportTicket, engine

from . import mock_gemini
from .conftest import Browser

PW = "password123"


def uname():
    return "c" + uuid.uuid4().hex[:8]


def code_in(html):
    return re.search(r'id="rcode"[^>]*>([A-Z0-9-]+)<', html).group(1)


def login(b, name, pw):
    return b.c.post("/login", data={"username": name, "password": pw, "csrf": b.csrf()}, follow_redirects=False).status_code == 303


@pytest.fixture
def shared(monkeypatch):
    import app.main as m
    monkeypatch.setattr(m, "SHARED_KEY", "GOOD_KEY")
    with SessionLocal.begin() as s:
        s.query(Counter).delete()
    return m


def test_recovery_code_full_cycle():
    b, other, name = Browser(), Browser(), uname()
    b.register(name)
    assert login(other, name, PW)
    bad = b.c.post("/settings/recovery", data={"password": "wrong-one", "csrf": b.csrf("/settings")})
    assert "rcode" not in bad.text
    r = b.c.post("/settings/recovery", data={"password": PW, "csrf": b.csrf("/settings")})
    code = code_in(r.text)
    assert r.headers["cache-control"] == "no-store"
    with engine.connect() as c:
        from sqlalchemy import text
        assert code.replace("-", "") not in str(c.execute(text("SELECT * FROM recovery")).all())
    c = Browser()
    assert "Забули пароль?" in c.c.get("/login").text
    r = c.c.post("/recover", data={"username": name, "code": code.lower().replace("-", " "), "password": "new-password-1", "csrf": c.csrf("/recover")})
    assert code_in(r.text) != code and c.c.get("/cabinet").status_code == 200
    assert other.c.get("/cabinet", follow_redirects=False).status_code == 303          # старі сеанси закрито
    n = Browser()
    assert not login(n, name, PW) and login(n, name, "new-password-1")
    x = Browser()                                                                       # використаний код не діє
    r = x.c.post("/recover", data={"username": name, "code": code, "password": "new-password-2", "csrf": x.csrf("/recover")})
    assert "не збігаються" in r.text


def test_recovery_and_login_are_rate_limited():
    b, name = Browser(), uname()
    b.register(name)
    x = Browser()
    for _ in range(5):
        x.c.post("/recover", data={"username": name, "code": "AAAA", "password": "new-password-1", "csrf": x.csrf("/recover")})
    assert "Забагато спроб" in x.c.post("/recover", data={"username": name, "code": "AAAA", "password": "new-password-1", "csrf": x.csrf("/recover")}).text
    for i in range(10):
        assert not login(x, name, f"wrong{i}")
    assert not login(x, name, PW)
    assert "Забагато спроб" in x.c.post("/login", data={"username": name, "password": PW, "csrf": x.csrf()}).text


def test_admin_is_hidden_and_reset_link_works_once(monkeypatch):
    admin, user, a, u = Browser(), Browser(), uname(), uname()
    admin.register(a), user.register(u)
    assert admin.c.get("/admin").status_code == 404                                      # адміністратора не задано
    monkeypatch.setenv("CHEFBOT_ADMIN", a.upper())
    assert user.c.get("/admin").status_code == 404
    assert user.c.post("/admin/reset", data={"username": a, "csrf": user.csrf("/settings")}).status_code == 404
    page = admin.c.post("/admin/reset", data={"username": u, "csrf": admin.csrf("/admin")}).text
    path = re.search(r"/reset/[\w-]{30,}", page).group(0)
    x = Browser()
    assert "Зберегти новий пароль" in x.c.get(path).text
    r = x.c.post(path, data={"password": "brand-new-pass", "csrf": x.csrf(path)})
    assert code_in(r.text)
    y = Browser()
    assert "вже використано" in y.c.get(path).text
    assert login(y, u, "brand-new-pass")


def test_support_ticket_reply_and_privacy(monkeypatch):
    admin, user, stranger, a = Browser(), Browser(), Browser(), uname()
    admin.register(a), user.register(uname()), stranger.register(uname())
    monkeypatch.setenv("CHEFBOT_ADMIN", a)
    page = user.c.post("/support", data={"text": "Я забула пароль <b>Марійка</b>", "csrf": user.csrf("/support")}).text
    assert "Автоматична відповідь" in page and "одноразове посилання" in page and "<b>Марійка" not in page
    with SessionLocal() as s:
        first = s.query(SupportTicket).order_by(SupportTicket.id.desc()).first()
        assert first.status == "auto"
    assert stranger.c.post(f"/support/{first.id}/more", data={"csrf": stranger.csrf("/support")}).status_code == 404
    assert "Марійка" not in admin.c.get("/admin").text                                   # відповів сам — власницю не турбуємо
    user.c.post(f"/support/{first.id}/more", data={"csrf": user.csrf("/support")})
    assert "Марійка" in admin.c.get("/admin").text                                       # «Не допомогло» — передано їй
    assert "Марійка" not in stranger.c.get("/support").text
    with engine.connect() as c:
        from sqlalchemy import text
        assert "Марійка" not in str(c.execute(text("SELECT text FROM support")).all())
    with SessionLocal() as s:
        tid = s.query(SupportTicket).order_by(SupportTicket.id.desc()).first().id
    assert stranger.c.post(f"/admin/support/{tid}", data={"reply": "хак", "csrf": stranger.csrf("/support")}).status_code == 404
    admin.c.post(f"/admin/support/{tid}", data={"reply": "Вже допомагаю", "action": "reply", "csrf": admin.csrf("/admin")})
    assert "Вже допомагаю" in user.c.get("/support").text


def test_shared_total_ceiling_and_refund(shared, monkeypatch):
    monkeypatch.setattr(ops, "SHARED_TOTAL", 2)
    names = [uname() for _ in range(3)]
    bs = [Browser() for _ in names]
    for b, n in zip(bs, names):
        b.register(n)
    assert all("без нейромережі" not in b.chat("Скільки грамів у 2 склянках борошна?").json()["tools"] for b in bs[:2])
    r = bs[2].chat("Чим замінити яйце?").json()
    assert r["tools"] == ["без нейромережі"] and r["quota"] == shared.SHARED_DAILY          # особистий ліміт не списано


def test_ai_down_gives_useful_answer_and_no_charge(shared):
    from app.agent import MODEL_CHAIN
    b = Browser()
    b.register(uname())
    mock_gemini.UNAVAILABLE.update(MODEL_CHAIN)
    try:
        r = b.chat("Рецепт сирників на 8 порцій").json()
    finally:
        mock_gemini.UNAVAILABLE.clear()
    assert r["retryable"] and "1000 г" in r["reply"] and r["quota"] == shared.SHARED_DAILY
    assert any(e["kind"] == "AIUnavailable" and "503" in e["place"] for e in ops.errors())


def test_broken_own_key_falls_back_to_shared(shared):
    b = Browser()
    b.register(uname())
    b.set_key("BAD_KEY")
    with SessionLocal.begin() as s:                    # ключ був чинним, коли його зберігали, а потім зламався
        from app.db import User
        from app.security import encrypt_key
        s.query(User).order_by(User.id.desc()).first().api_key_enc = encrypt_key("BAD_KEY")
    r = b.chat("Скільки грамів у 2 склянках борошна?").json()
    assert not r["error"] and "convert_units" in r["tools"]


@pytest.mark.parametrize("q,want", [
    ("Скільки грамів у 2 склянках борошна?", "265 г"),
    ("скільки грамів у склянці цукру", "г"),
    ("350 F — це скільки °C?", "177 °C"),
    ("Чим замінити яйця в сирниках?", "льону"),
    ("Скільки калорій у порції плову?", "ккал"),
    ("Дай рецепт сирників на 8 порцій", "1000 г"),
    ("рецепт борщу", "1. "),
    ("У сина алергія на горіхи — запам'ятай", "нічого не записала"),
    ("Склади меню на тиждень для родини", "«Меню»"),
    ("Додай плов в покупки", "нічого не додаю"),
    ("я забула пароль", "Забули пароль"),
    ("чи потрібен ключ", "Ні."),
])
def test_answers_without_ai(q, want):
    assert want in assist.answer(q, kitchen.RECIPES, [], {})


def test_code_answers_respect_family_and_do_not_guess():
    fam = [{"name": "Оля", "allergies": ["молоко", "яйця"], "vegetarian": False}]
    r = assist.answer("рецепт сирників", kitchen.RECIPES, fam, {})
    assert "Не підходить: Оля" in r and r.index("Не підходить") < r.index("порц")
    listed = assist.answer("щось з куркою і рисом", kitchen.RECIPES, fam, {})
    bad = [x["name"] for x in kitchen.RECIPES if kitchen.conflicts(x, fam)]
    assert not any(f"- {n} ·" in listed for n in bad)
    assert "Зараз я розумію" in assist.answer("розкажи про квантову фізику", kitchen.RECIPES, [], {})


@pytest.mark.parametrize("q", ["Що приготувати на недільний сніданок для всієї родини?", "Яке вино до стейка?",
                               "В якому стилі накрити стіл до вечері при свічках?", "Щось легке на вечерю", "Який соус до курки?",
                               "Що випити до лосося?", "У мене є курка, броколі й вершки", "привіт", "???", "Сирники на 8 порцій"])
def test_code_answers_never_crash(q):
    out = assist.answer(q, kitchen.RECIPES, [], {})
    assert len(out) > len(assist.INTRO) + 20
    assert faq.find(q) is None                         # кулінарне питання не плутаємо з питанням про програму


def test_safety_check_works_without_ai():
    b = Browser()
    b.register(uname())
    assert "103" in b.chat("після їжі набрякло горло").json()["reply"] or "103" in b.chat("набряк квінке").json()["reply"]


def test_crash_is_logged_without_personal_data(monkeypatch):
    from fastapi.testclient import TestClient
    import app.main as m
    b = Browser()
    b.register(uname())
    c = TestClient(m.app, raise_server_exceptions=False, cookies=b.c.cookies)
    monkeypatch.setattr(kitchen, "table_style", lambda *a, **k: (_ for _ in ()).throw(ValueError("секрет Марійки")))
    r = c.get("/recipes/r01")
    assert r.status_code == 500 and "вже записали" in r.text and "Марійки" not in r.text
    e = next(x for x in ops.errors() if x["kind"] == "ValueError")
    assert "/recipes/{key}" in e["place"] and "Марійки" not in str(e)
    c.get("/recipes/r02")
    with SessionLocal() as s:
        assert s.get(ErrorLog, e["id"]).count == 2


def test_status_is_public_and_impersonal():
    b, name = Browser(), uname()
    b.register(name)
    b.c.post("/support", data={"text": "Дуже особисте звернення", "csrf": b.csrf("/support")})
    r = Browser().c.get("/status.json")
    st = r.json()
    assert r.status_code == 200 and st["ok"] and "support_waiting" in st["problems"] and "shared_key_missing" in st["problems"]
    assert name not in r.text and "особисте" not in r.text and st["counting"] is True and st["today"]["register"] >= 1


def test_account_delete_removes_recovery_and_tickets():
    b, name = Browser(), uname()
    b.register(name)
    b.c.post("/settings/recovery", data={"password": PW, "csrf": b.csrf("/settings")})
    b.c.post("/support", data={"text": "питання", "csrf": b.csrf("/support")})
    with SessionLocal() as s:
        from app.db import User
        uid = s.query(User).order_by(User.id.desc()).first().id
    b.c.post("/account/delete", data={"password": PW, "csrf": b.csrf("/settings")})
    with SessionLocal() as s:
        from app.db import Recovery
        assert s.get(Recovery, uid) is None and not s.query(SupportTicket).filter_by(user_id=uid).count()


def test_new_pages_are_translated():
    b = Browser()
    b.register(uname())
    cyr = re.compile(r"[а-яіїєґ]{3,}", re.I)
    for lang in ("en", "fr", "it", "de"):
        b.c.get(f"/lang/{lang}?next=/chat")
        for path in ("/support", "/recover", "/settings", "/cabinet"):
            html = re.sub(r"<script.*?</script>|<style.*?</style>|<details class=\"langsw\".*?</details>", "", b.c.get(path).text, flags=re.S)
            left = [t.strip() for t in re.findall(r">([^<>]+)<", html) if cyr.search(t)]
            assert not left, (lang, path, left[:8])


def test_beat_counts_visits_minutes_once_per_minute():
    b = Browser()
    b.register(uname())
    h = {"X-CSRF-Token": b.csrf("/settings")}
    before = ops.stats(ops.today())
    for _ in range(3):
        assert b.c.post("/api/beat", headers=h, json={}).status_code == 200
    after = ops.stats(ops.today())
    assert after["visitors"] - before["visitors"] == 1 and after["visits"] - before["visits"] == 1
    assert 1 <= after["minutes"] - before["minutes"] <= 2
    assert Browser().c.post("/api/beat", json={}, follow_redirects=False).status_code == 303


def test_browser_error_is_logged_without_details():
    b = Browser()
    b.register(uname())
    h = {"X-CSRF-Token": b.csrf("/settings")}
    b.c.post("/api/oops", headers=h, json={"kind": "js", "page": "/recipes/r12?q=Марійка", "src": "http://x/js/uk/home.js?v=1", "line": 42})
    b.c.post("/api/oops", headers=h, json={"kind": "js", "page": "/<img src=x>", "src": "javascript:alert(1)", "line": -5})
    places = [e["place"] for e in ops.errors() if e["kind"] == "BrowserError"]
    assert "/recipes/{key} · home.js:42" in places and "/? · сторінка:0" in places


def test_friendly_pages_instead_of_raw_json():
    b = Browser()
    b.register(uname())
    html = {"accept": "text/html"}
    r = b.c.get("/recipes/r9999", headers=html)
    assert r.status_code == 404 and "Такої сторінки або рецепта немає" in r.text and "detail" not in r.text
    r = b.c.post("/shopping/clear", data={"csrf": "старий"}, headers=html)
    assert r.status_code == 400 and "надто довго" in r.text
    assert b.c.post("/shopping/add", data={}, headers=html).status_code in (400, 422)
    assert Browser().c.get("/menu", headers=html, follow_redirects=False).status_code == 303
    page = b.c.get("/chat").text
    assert 'id="trouble"' in page and "/api/beat" in page


def test_action_done_before_failure_is_not_repeated_with_other_key(shared, monkeypatch):
    m, calls = shared, []

    def answer(uid, key, *a, **k):
        calls.append(key)
        return m.cb_agent.Reply("Продукти вже додано", ["помилка API"], fixed=True, debug={"done": ["Сирники"]})
    monkeypatch.setattr(m.cb_agent, "answer", answer)
    b = Browser()
    b.register(uname())
    b.set_key()
    r = b.chat("Додай сирники в покупки").json()
    assert len(calls) == 1 and "вже додано" in r["reply"] and not r["retryable"]


def test_sesame_and_kefir_guard_works_without_ai():
    fam = [{"name": "Оля", "allergies": ["молоко"], "vegetarian": False}]
    kefir = next(r for r in kitchen.RECIPES if any("кефір" in a[0].lower() for a in r["amounts"]))
    assert "Не підходить: Оля" in assist.answer("рецепт " + kefir["name"], kitchen.RECIPES, fam, {})


def fake_gemini(monkeypatch, body, sent):
    import json
    from app import fridge_scan

    class R:
        status_code = 200
        def json(self): return {"candidates": [{"content": {"parts": [{"text": json.dumps(body)}]}}]}
    monkeypatch.setattr(fridge_scan, "_call", lambda m, k, p: sent.append(p) or R())


def last_ticket():
    with SessionLocal() as s:
        return s.query(SupportTicket).order_by(SupportTicket.id.desc()).first()


def test_support_answers_itself_or_leaves_for_owner(shared, monkeypatch):
    sent, b = [], Browser()
    b.register(uname())
    send = lambda text: b.c.post("/support", data={"text": text, "csrf": b.csrf("/support")})
    fake_gemini(monkeypatch, {"answered": True, "reply": "Відкрийте «Меню».", "topic": "menu"}, sent)
    send("куди поділися мої страви на тиждень")
    assert last_ticket().status == "auto" and last_ticket().reply == "Відкрийте «Меню»." and len(sent) == 1
    fake_gemini(monkeypatch, {"answered": False, "reply": "Ми все виправили!", "topic": "recipes"}, sent)
    send("у борщі переплутані кроки")
    assert last_ticket().status == "open" and last_ticket().reply is None                 # невпевнена відповідь людині не показується
    n = len(sent)
    for text in ("поверніть кошти", "застосунок не показав алерген у супі", "після страви задихаюся", "хтось зламав мій кабінет"):
        send(text)
        assert last_ticket().status == "open", text
    assert len(sent) == n                                                                  # такі звернення автомату не віддаємо
    st = Browser().c.get("/status.json")
    assert st.json()["support_topics"].get("menu") and "борщі" not in st.text


def test_support_survives_broken_ai(shared, monkeypatch):
    from app import fridge_scan
    monkeypatch.setattr(fridge_scan, "_call", lambda *a: (_ for _ in ()).throw(OSError("нема мережі")))
    b = Browser()
    b.register(uname())
    assert "Звернення отримано" in b.c.post("/support", data={"text": "щось дивне з фото", "csrf": b.csrf("/support")}).text
    assert last_ticket().status == "open"


# ── Сканер холодильника: жодна відмова не лишається непомітною ───────────────
def _jpeg(fmt="JPEG"):
    import io
    from PIL import Image
    out = io.BytesIO()
    Image.new("RGB", (64, 64), "white").save(out, fmt)
    return out.getvalue()


def test_scan_uses_shared_key_when_own_fails_and_logs_reason(shared, monkeypatch):
    from app import fridge_scan
    keys = []

    def fake(photos, key, models, boxes=False):
        keys.append(key)
        if key != shared.SHARED_KEY:
            raise fridge_scan.ScanError("Ключ не підходить", "403")
        return [{"name": "молоко", "amount": ""}]
    monkeypatch.setattr(fridge_scan, "recognize", fake)
    monkeypatch.setattr(shared, "SHARED_KEY", "SHARED")
    b = Browser()
    b.register(uname())
    b.set_key()
    r = b.c.post("/fridge/scan", files={"photos": ("f.jpg", _jpeg(), "image/jpeg")}, data={"csrf": b.csrf("/settings")})
    assert "Розпізнано продуктів: 1" in r.text and len(keys) == 2 and keys[-1] == "SHARED"
    assert any(e["kind"] == "ScanError" and "фото · 403" in e["place"] for e in ops.errors())


def test_heic_photo_is_readable():
    pytest.importorskip("pillow_heif").register_heif_opener()
    from app import fridge_scan
    assert fridge_scan.prepare(_jpeg("HEIF"))[:2] == b"\xff\xd8"


def test_camera_refusal_is_counted_without_details():
    b = Browser()
    b.register(uname())
    h = {"X-CSRF-Token": b.csrf("/settings"), "User-Agent": "Mozilla/5.0 (Linux; Android 14; wv) Telegram-Android"}
    before = ops.stats(ops.today())["cam_fail"]
    b.c.post("/api/oops", headers=h, json={"kind": "cam", "page": "/fridge", "src": "denied"})
    b.c.post("/api/oops", headers=h, json={"kind": "cam", "page": "/fridge", "src": "<b>Марійка"})
    places = [e["place"] for e in ops.errors() if e["kind"] == "CameraIssue"]
    assert ops.stats(ops.today())["cam_fail"] == before + 2
    assert "холодильник · доступ заборонено · вбудований браузер" in places and not any("Марійка" in p for p in places)


def test_hidden_really_hides_buttons():
    """.btn задає display, тому без цього правила кнопка живого сканування була видима там, де камера не працює."""
    css = Browser().c.get("/static/style.css").text
    assert "[hidden] { display: none !important; }" in css
