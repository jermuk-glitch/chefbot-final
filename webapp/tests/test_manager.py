"""Агент-менеджер у Telegram: слухає лише власницю, нічого не надсилає людині без її кнопки."""
import re

import pytest

from app import manager, ops
from app.db import Counter, SessionLocal, Setting, SupportTicket, engine

from .conftest import Browser
from .test_care import last_ticket, uname

OWNER = 777


@pytest.fixture
def tg(monkeypatch):
    sent = []

    def call(method, **data):
        sent.append((method, data))
        return {"ok": True, "result": {"username": "chef_test_bot"}}
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "1:test")
    monkeypatch.setattr(manager, "call", call)
    monkeypatch.setattr(manager, "in_background", lambda fn, *a: fn(*a))
    with SessionLocal.begin() as s:
        s.query(Setting).delete()
        s.query(Counter).filter(Counter.key.like("tg_err%")).delete()
    return sent


def hook(update, secret=None):
    return Browser().c.post("/telegram/hook", json=update,
                            headers={"X-Telegram-Bot-Api-Secret-Token": manager.hook_secret() if secret is None else secret})


def says(chat, text, reply_to=None):
    m = {"chat": {"id": chat, "type": "private"}, "text": text}
    if reply_to:
        m["reply_to_message"] = {"text": reply_to}
    return hook({"message": m})


def press(chat, data):
    return hook({"callback_query": {"id": "1", "data": data, "message": {"chat": {"id": chat, "type": "private"}}}})


def texts(sent):
    return [d["text"] for m, d in sent if m == "sendMessage"]


def open_ticket(text="поверніть кошти за підписку"):
    b = Browser()
    b.register(uname())
    b.c.post("/support", data={"text": text, "csrf": b.csrf("/support")})
    return b, last_ticket()


def test_link_answer_and_deliver(tg, monkeypatch):
    a, name = Browser(), uname()
    a.register(name)
    monkeypatch.setenv("CHEFBOT_ADMIN", name)
    page = a.c.post("/admin/telegram", data={"csrf": a.csrf("/admin")}).text
    code = re.search(r"t\.me/chef_test_bot\?start=([\w-]+)", page).group(1)
    says(666, "/start не-той-код")
    assert not manager.connected()
    says(OWNER, f"/start {code}")
    assert manager.connected() and "Підключено" in a.c.get("/admin").text
    says(666, f"/start {code}")                                        # код одноразовий: чужий чат не перехопить бота
    assert manager.get("tg_owner") == str(OWNER)
    with engine.connect() as c:
        from sqlalchemy import text
        assert str(OWNER) not in str(c.execute(text("SELECT value FROM settings_kv")).all())

    tg.clear()
    user, t = open_ticket()
    note = texts(tg)[0]
    assert f"Звернення №{t.id}" in note and "кошти" in note
    says(OWNER, "Вибачте, ChefBot безкоштовний.", reply_to=note)
    assert "ChefBot безкоштовний" not in user.c.get("/support").text    # поки що лише чернетка
    press(OWNER, f"send:{t.id}")
    assert "ChefBot безкоштовний" in user.c.get("/support").text
    press(OWNER, f"send:{t.id}")                                        # повторна доставка від Telegram нічого не змінює
    assert "уже опрацьовано" in texts(tg)[-1]


def test_strangers_and_forged_requests_are_ignored(tg):
    manager.put("tg_owner", str(OWNER))
    _, t = open_ticket()
    tg.clear()
    assert press(666, f"close:{t.id}").status_code == 200
    says(666, "/stan")
    hook({"message": {"chat": {"id": OWNER, "type": "group"}, "text": "/stan"}})
    assert not texts(tg) and last_ticket().status == "open"
    assert hook({"message": {}}, secret="підробка".encode().hex()).status_code == 404


def test_closed_list_of_actions(tg):
    manager.put("tg_owner", str(OWNER))
    _, t = open_ticket()
    for bad in (f"delete:{t.id}", f"reset:{t.id}", "send:99999999", "close:abc", ""):
        assert press(OWNER, bad).status_code == 200
    assert last_ticket().status == "open"
    press(OWNER, f"close:{t.id}")
    assert last_ticket().status == "closed"


def test_new_crash_is_reported_once_without_user_data(tg):
    manager.put("tg_owner", str(OWNER))
    tg.clear()
    for _ in range(3):
        manager.crashed(ops.record_error(ValueError("секрет Марійки"), "GET /recipes/{key}/" + uname()))
    n = len(texts(tg))
    fp = [ops.record_error(None, "GET /одна-й-та-сама", kind="KeyError") for _ in range(3)][-1]
    manager.crashed(fp)
    assert n == 3 and len(texts(tg)) == 3 and "Марійки" not in str(tg)


def test_silent_without_token(monkeypatch):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.setattr(manager.httpx, "post", lambda *a, **k: pytest.fail("без ключа нічого не надсилаємо"))
    _, t = open_ticket()
    assert t.status == "open" and hook({"message": {}}).status_code == 404


def test_easy_question_does_not_disturb_owner(tg):
    manager.put("tg_owner", str(OWNER))
    tg.clear()
    open_ticket("де змінити мову")
    says(OWNER, "/stan")
    assert len(texts(tg)) == 1 and "Сьогодні" in texts(tg)[0]
