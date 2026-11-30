"""Картка страви, якою можна поділитися: 1080×1350 (Instagram-допис) або 1200×630 (прев'ю Telegram/Facebook).

Фото страви, назва шрифтом Cormorant, час і порції, підпис ChefBot. Малює код (Pillow),
готові картинки кешуються в пам'яті за ключем (страва, мова, формат).
"""
from functools import lru_cache
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont

BASE = Path(__file__).parent
FONTS = BASE / "fonts"
IMG = BASE / "static" / "img"
SIZES = {"post": (1080, 1350), "og": (1200, 630), "story": (1080, 1920)}
INK, GOLD, CREAM = (23, 20, 17), (201, 168, 76), (244, 237, 225)


def _font(name: str, size: int):
    return ImageFont.truetype(str(FONTS / name), size)


def _wrap(draw, text: str, font, width: int, max_lines: int) -> list[str]:
    words, lines, cur = text.split(), [], ""
    for w in words:
        t = (cur + " " + w).strip()
        if draw.textlength(t, font=font) <= width:
            cur = t
        else:
            if cur:
                lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        while lines[-1] and draw.textlength(lines[-1] + "…", font=font) > width:
            lines[-1] = lines[-1][:-1]
        lines[-1] = lines[-1].rstrip(" ,.") + "…"
    return lines


def _cover(photo: Image.Image, w: int, h: int) -> Image.Image:
    pw, ph = photo.size
    k = max(w / pw, h / ph)
    photo = photo.resize((int(pw * k + .5), int(ph * k + .5)), Image.LANCZOS)
    x, y = (photo.width - w) // 2, (photo.height - h) // 2
    return photo.crop((x, y, x + w, y + h))


@lru_cache(maxsize=256)
def card_png(name: str, img: str | None, meta: str, tagline: str, fmt: str = "post") -> bytes:
    w, h = SIZES.get(fmt, SIZES["post"])
    canvas = Image.new("RGB", (w, h), INK)
    src = IMG / img if img and (IMG / img).is_file() else IMG / "cover.jpg"
    try:
        photo = Image.open(src).convert("RGB")
    except OSError:
        photo = Image.new("RGB", (w, h), (60, 50, 40))
    if fmt == "og":                       # горизонтально: фото праворуч, текст ліворуч
        pw = int(w * .52)
        canvas.paste(_cover(photo, pw, h), (w - pw, 0))
        grad = Image.linear_gradient("L").rotate(-90).resize((160, h))
        canvas.paste(Image.new("RGB", (160, h), INK), (w - pw, 0), grad)
        box = (64, 0, w - pw + 40, h)
    else:                                  # вертикально: фото згори, текст на темному внизу
        ph = int(h * (.60 if fmt == "post" else .62))
        canvas.paste(_cover(photo, w, ph), (0, 0))
        grad = Image.linear_gradient("L").resize((w, 260))
        canvas.paste(Image.new("RGB", (w, 260), INK), (0, ph - 260), grad)
        box = (72, ph - 40, w - 72, h)
    d = ImageDraw.Draw(canvas)
    x0, y0, x1, y1 = box
    tw = x1 - x0
    big = 96 if fmt != "og" else 70
    title = _font("Cormorant-600.ttf", big)
    lines = _wrap(d, name, title, tw, 3 if fmt != "og" else 4)
    sub = _font("Inter-500.ttf", 30 if fmt != "og" else 26)
    ital = _font("Cormorant-500i.ttf", 44 if fmt != "og" else 36)
    line_h = int(big * 1.05)
    bsize = 54 if fmt != "og" else 46
    brand_y = y1 - (96 if fmt != "og" else 74)
    tag_y = brand_y - (ital.size + 46)
    rule_y = tag_y - 28
    title_y = rule_y - 22 - len(lines) * line_h
    meta_y = title_y - 52
    if fmt == "og":                         # по центру лівої колонки
        meta_y = y0 + max(40, (h - (brand_y - meta_y) - 40) // 2 - 30)
        shift = meta_y - (title_y - 52)
        title_y, rule_y, tag_y = title_y + shift, rule_y + shift, tag_y + shift
    d.text((x0, meta_y), meta.upper(), font=sub, fill=GOLD)
    y = title_y
    for ln in lines:
        d.text((x0, y), ln, font=title, fill=CREAM)
        y += line_h
    d.line((x0, rule_y, x0 + 90, rule_y), fill=GOLD, width=3)
    d.text((x0, tag_y), tagline, font=ital, fill=(226, 215, 197))
    bf = _font("Cormorant-600.ttf", bsize)
    d.text((x0, brand_y), "Chef", font=bf, fill=CREAM)
    d.text((x0 + d.textlength("Chef", font=bf), brand_y), "Bot", font=_font("Cormorant-500i.ttf", bsize), fill=GOLD)
    out = BytesIO()
    canvas.save(out, "PNG", optimize=True)
    return out.getvalue()
