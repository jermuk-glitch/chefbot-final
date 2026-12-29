"""База даних ChefBot: користувачі, родина, обране, власні рецепти, покупки, історія чату.

Локально — SQLite-файл, на Railway — Postgres (змінна DATABASE_URL).
Кожен запис прив'язаний до user_id: усі запити фільтруються за ним, тож
користувачі не бачать даних одне одного.

Шифрування: особисті поля мають тип Enc* — SQLAlchemy шифрує їх перед записом
і розшифровує після читання (див. security.py). Відкриті лише службові поля:
id, user_id, роль повідомлення, позначки, дати, хеш пароля і HMAC логіна.
"""
import json
import os
from datetime import datetime, timezone

from sqlalchemy import (Boolean, DateTime, ForeignKey, Integer, String, Text, TypeDecorator, create_engine,
                        inspect, select)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker

from .security import decrypt, encrypt


class EncText(TypeDecorator):
    """Рядок, який у БД зберігається як шифротекст Fernet."""
    impl = Text
    cache_ok = True

    def process_bind_param(self, value, dialect):
        return None if value is None else encrypt(str(value))

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        plain = decrypt(value)
        return self.cast(plain) if plain is not None else self.undecryptable()

    @staticmethod
    def cast(plain):
        return plain

    @staticmethod
    def undecryptable():
        return "[не вдалося розшифрувати: інший ENCRYPTION_KEY]"


class EncJSON(EncText):
    """Список чи словник, збережений як зашифрований JSON."""
    cache_ok = True

    def process_bind_param(self, value, dialect):
        return None if value is None else encrypt(json.dumps(value, ensure_ascii=False))

    @staticmethod
    def cast(plain):
        return json.loads(plain)

    @staticmethod
    def undecryptable():
        return []


def _database_url() -> str:
    url = os.getenv("DATABASE_URL", "sqlite:///./chefbot.db")
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://"):]
    if url.startswith("postgresql://"):
        url = "postgresql+psycopg://" + url[len("postgresql://"):]
    return url


DATABASE_URL = _database_url()
engine = create_engine(DATABASE_URL, pool_pre_ping=True,
                       connect_args={"check_same_thread": False} if DATABASE_URL.startswith("sqlite") else {})
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)


def now_utc():
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    username_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)  # HMAC логіна для пошуку
    username: Mapped[str] = mapped_column(EncText)                                   # логін для показу
    password_hash: Mapped[str] = mapped_column(String(300))                          # scrypt
    api_key_enc: Mapped[str | None] = mapped_column(Text, nullable=True)             # Gemini-ключ (Fernet)
    model_id: Mapped[str] = mapped_column(EncText, default="gemini-3.5-flash-lite")
    default_servings: Mapped[int] = mapped_column(Integer, default=4)               # скільки порцій зазвичай
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc)


class Profile(Base):
    """Особистий профіль власника кабінету: як звертатися, дієти, що не любить, рівень, час на готування."""
    __tablename__ = "profiles"
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    display_name: Mapped[str | None] = mapped_column(EncText, nullable=True)
    diets: Mapped[list] = mapped_column(EncJSON, default=list)
    dislikes: Mapped[list] = mapped_column(EncJSON, default=list)
    skill: Mapped[str | None] = mapped_column(EncText, nullable=True)        # початківець | впевнено | професійно
    max_minutes: Mapped[str | None] = mapped_column(EncText, nullable=True)  # час на готування в будні
    about: Mapped[str | None] = mapped_column(EncText, nullable=True)        # вільна примітка («готую для двох дітей»)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc, onupdate=now_utc)

    def as_dict(self) -> dict:
        return {"name": self.display_name or "", "diets": list(self.diets or []), "dislikes": list(self.dislikes or []),
                "skill": self.skill or "", "max_minutes": self.max_minutes or "", "about": self.about or ""}


class FamilyMember(Base):
    """Довготривала пам'ять про родину: алергії й вегетаріанство кожного."""
    __tablename__ = "family"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(EncText)
    allergies: Mapped[list] = mapped_column(EncJSON, default=list)
    vegetarian: Mapped[bool] = mapped_column(Boolean, default=False)

    def as_dict(self) -> dict:
        return {"id": self.id, "name": self.name, "allergies": list(self.allergies or []), "vegetarian": self.vegetarian}


class Favorite(Base):
    __tablename__ = "favorites"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    recipe_key: Mapped[str] = mapped_column(String(16))


class OwnRecipe(Base):
    """Власні рецепти користувача: бачить і знаходить у чаті лише він."""
    __tablename__ = "own_recipes"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    data: Mapped[dict] = mapped_column(EncJSON)  # name, category, time, servings, description, ingredients, amounts, steps…
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc)

    def as_recipe(self) -> dict:
        r = dict(self.data or {})
        r.update(key=f"u{self.id}", own=True)
        r.setdefault("img", None)
        return r


class ShoppingItem(Base):
    __tablename__ = "shopping"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(EncText)
    qty: Mapped[str] = mapped_column(EncText, default="")
    source: Mapped[str] = mapped_column(EncText, default="")   # для якої страви
    done: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc)


class ChatMessage(Base):
    __tablename__ = "messages"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    role: Mapped[str] = mapped_column(String(12))                 # user | assistant
    content: Mapped[str] = mapped_column(EncText)
    tools: Mapped[str] = mapped_column(EncText, default="")
    is_fixed: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc)


class MenuPlan(Base):
    """Тижневе меню родини: 7 днів × обід і вечеря (ключі рецептів), зашифровано як і решта даних."""
    __tablename__ = "menus"
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    data: Mapped[dict] = mapped_column(EncJSON)  # {"days": [{"day": "Пн", "lunch": "r12", "dinner": "r09"}], "servings": 4}
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc, onupdate=now_utc)


class UserPrefs(Base):
    """Що запам'ятати між входами: тема оформлення, остання відкрита сторінка, обрана страва на головній."""
    __tablename__ = "prefs"
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    data: Mapped[dict] = mapped_column(EncJSON)  # {"theme": "dark", "last_path": "/menu", "dish": "r09"}
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc, onupdate=now_utc)


class Household(Base):
    """Спільна родина: кілька кабінетів з одним списком покупок. Вступ — за кодом запрошення."""
    __tablename__ = "households"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    code: Mapped[str] = mapped_column(String(16), unique=True, index=True)
    name: Mapped[str] = mapped_column(EncText)
    owner_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc)


class HouseholdMember(Base):
    __tablename__ = "household_members"
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    household_id: Mapped[int] = mapped_column(ForeignKey("households.id", ondelete="CASCADE"), index=True)
    joined_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc)


class RecipeNote(Base):
    """Особиста нотатка й оцінка до страви: «зменшила цукор — вийшло краще». Бачить лише автор."""
    __tablename__ = "recipe_notes"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    recipe_key: Mapped[str] = mapped_column(String(16))
    rating: Mapped[int | None] = mapped_column(Integer, nullable=True)   # 1–5
    note: Mapped[str | None] = mapped_column(EncText, nullable=True)
    cooked: Mapped[int] = mapped_column(Integer, default=0)                # скільки разів готували
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc, onupdate=now_utc)

    def as_dict(self) -> dict:
        return {"rating": self.rating, "note": self.note or "", "cooked": self.cooked or 0,
                "updated": self.updated_at.strftime("%d.%m.%Y") if self.updated_at else ""}


class Counter(Base):
    """Лічильники: денні ліміти, спроби входу, статистика за день. Особистих даних тут немає."""
    __tablename__ = "counters"
    key: Mapped[str] = mapped_column(String(120), primary_key=True)
    value: Mapped[int] = mapped_column(Integer, default=0)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


class Recovery(Base):
    """Код відновлення пароля. Зберігаємо лише scrypt-хеш: сам код бачить тільки власник, один раз."""
    __tablename__ = "recovery"
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    code_hash: Mapped[str] = mapped_column(String(300))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc)


class ResetLink(Base):
    """Одноразове посилання для нового пароля: його створює адміністратор для тих, хто не має коду."""
    __tablename__ = "reset_links"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class ErrorLog(Base):
    """Журнал збоїв: однакові помилки складаються в один рядок. Без тексту людини, логіна й ключів."""
    __tablename__ = "error_log"
    fingerprint: Mapped[str] = mapped_column(String(16), primary_key=True)
    kind: Mapped[str] = mapped_column(String(80))      # клас помилки
    place: Mapped[str] = mapped_column(String(200))    # маршрут і рядок коду
    count: Mapped[int] = mapped_column(Integer, default=1)
    build: Mapped[str] = mapped_column(String(16), default="")
    first_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc)
    last_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc)


class SupportTicket(Base):
    """Звернення до підтримки і відповідь на нього."""
    __tablename__ = "support"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    text: Mapped[str] = mapped_column(EncText)
    reply: Mapped[str | None] = mapped_column(EncText, nullable=True)
    status: Mapped[str] = mapped_column(String(12), default="open", index=True)   # open | answered | closed
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc)
    replied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class Setting(Base):
    """Службові налаштування застосунку (прив'язаний чат власниці, чернетки відповідей). Значення зашифровані."""
    __tablename__ = "settings_kv"
    key: Mapped[str] = mapped_column(String(60), primary_key=True)
    value: Mapped[str] = mapped_column(EncText)


class LearnedPlace(Base):
    """Населений пункт, якого не було у вбудованому довіднику: сайт знайшов його на відкритій карті, коли людина
    його шукала, і додав у базу — далі він знаходиться миттєво для всіх. Це відкриті географічні дані, не особисті.
    verified=False — пункт прийшов із браузера людини, а сервер ще не підтвердив його на карті: його бачить
    лише той, хто додав, доки перевірка не пройде."""
    __tablename__ = "learned_places"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(80))
    norm: Mapped[str] = mapped_column(String(80), index=True)
    label: Mapped[str] = mapped_column(String(200))
    kind: Mapped[str] = mapped_column(String(24), default="")
    country: Mapped[str] = mapped_column(String(60), default="")
    cc: Mapped[str] = mapped_column(String(4), default="")
    lat: Mapped[float] = mapped_column()
    lng: Mapped[float] = mapped_column()
    source: Mapped[str] = mapped_column(String(16), default="")       # photon | nominatim | browser
    verified: Mapped[bool] = mapped_column(Boolean, default=True)
    added_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    uses: Mapped[int] = mapped_column(Integer, default=1)
    names: Mapped[str | None] = mapped_column(Text, nullable=True)     # {"en": {"name": "Munich", "label": "…"}}
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc)


USER_TABLES = (Recovery, ResetLink, SupportTicket, ChatMessage, ShoppingItem, OwnRecipe, Favorite, FamilyMember, Profile, MenuPlan, UserPrefs,
               RecipeNote, HouseholdMember)


def profile_of(session, user_id: int) -> dict:
    p = session.get(Profile, user_id)
    return p.as_dict() if p else Profile(user_id=user_id).as_dict()


def get_or_create_profile(session, user_id: int) -> Profile:
    p = session.get(Profile, user_id)
    if p is None:
        p = Profile(user_id=user_id, diets=[], dislikes=[])
        session.add(p)
        session.flush()
    return p


def split_list(value: str | None) -> list[str]:
    return [x.strip() for x in (value or "").split(",") if x.strip()]


def init_db():
    insp = inspect(engine)
    if insp.has_table("users") and "username_hash" not in {c["name"] for c in insp.get_columns("users")}:
        raise RuntimeError("База створена іншою версією застосунку. Локально видаліть chefbot.db і перезапустіть.")
    Base.metadata.create_all(engine)
    # нові колонки в уже створених таблицях (create_all їх не додає)
    insp = inspect(engine)
    if insp.has_table("learned_places") and "names" not in {c["name"] for c in insp.get_columns("learned_places")}:
        from sqlalchemy import text
        with engine.begin() as c:
            c.execute(text("ALTER TABLE learned_places ADD COLUMN names TEXT"))


def menu_of(session, user_id: int) -> dict | None:
    m = session.get(MenuPlan, user_id)
    return dict(m.data) if m and m.data else None


def save_menu(session, user_id: int, data: dict) -> None:
    m = session.get(MenuPlan, user_id)
    if m is None:
        session.add(MenuPlan(user_id=user_id, data=data))
    else:
        m.data = data


def prefs_of(session, user_id: int) -> dict:
    p = session.get(UserPrefs, user_id)
    return dict(p.data) if p and isinstance(p.data, dict) else {}


def update_prefs(session, user_id: int, **changes) -> dict:
    """Зливає зміни в збережені налаштування; повертає нові. None — прибрати ключ."""
    p = session.get(UserPrefs, user_id)
    data = dict(p.data) if p and isinstance(p.data, dict) else {}
    for k, v in changes.items():
        if v is None:
            data.pop(k, None)
        else:
            data[k] = v
    if p is None:
        session.add(UserPrefs(user_id=user_id, data=data))
    else:
        p.data = data
    return data


def family_of(session, user_id: int) -> list[dict]:
    rows = session.scalars(select(FamilyMember).where(FamilyMember.user_id == user_id).order_by(FamilyMember.id)).all()
    return [m.as_dict() for m in rows]


def own_recipes_of(session, user_id: int) -> list[dict]:
    rows = session.scalars(select(OwnRecipe).where(OwnRecipe.user_id == user_id).order_by(OwnRecipe.id)).all()
    return [r.as_recipe() for r in rows]


def favorites_of(session, user_id: int) -> set[str]:
    return set(session.scalars(select(Favorite.recipe_key).where(Favorite.user_id == user_id)).all())


def household_of(session, user_id: int) -> Household | None:
    m = session.get(HouseholdMember, user_id)
    return session.get(Household, m.household_id) if m else None


def shop_users(session, user_id: int) -> list[int]:
    """Чий список покупок бачить людина: свій або спільний усієї родини."""
    m = session.get(HouseholdMember, user_id)
    if not m:
        return [user_id]
    return list(session.scalars(select(HouseholdMember.user_id).where(HouseholdMember.household_id == m.household_id)).all())


def shopping_of(session, user_id: int) -> list[ShoppingItem]:
    return list(session.scalars(select(ShoppingItem).where(ShoppingItem.user_id.in_(shop_users(session, user_id)))
                                .order_by(ShoppingItem.done, ShoppingItem.id)).all())


def notes_of(session, user_id: int) -> dict[str, dict]:
    rows = session.scalars(select(RecipeNote).where(RecipeNote.user_id == user_id)).all()
    return {n.recipe_key: n.as_dict() for n in rows}


def note_of(session, user_id: int, key: str) -> RecipeNote | None:
    return session.scalar(select(RecipeNote).where(RecipeNote.user_id == user_id, RecipeNote.recipe_key == key))
