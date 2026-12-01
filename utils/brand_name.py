"""Нормализация имён брендов для каталога.

Правила из ТЗ SEO-аудита 24.11 (п.4.5 + напоминание от 16.11):
- Кириллические бренды — все слова с заглавной буквы: «КОБОР»/«кобор» →
  «Кобор», «гриль-мастер» → «Гриль-Мастер», «Проммаш» → «Проммаш».
- Латинские слова, целиком набранные капсом и без цифр, — в Title case:
  «KAYMAN» → «Kayman», «MECON» → «Mecon». Это прямое напоминание аудитора
  «вернуть исходные названия и менять только слова, целиком набранные капсом
  и без цифр» от 16.11.
- Слова с цифрами или модельные коды — НЕ трогаем:
  «PSF 600 E», «Roller Grill PSF 600 E» остаются как есть.

Нормализация — единственная точка истины для поиска/создания бренда на
бэке; воркеры (BIO/Equip) не трогают, сервер нормализует всё на приёме
(см. routes/brands_statuses.py и lookup-места в routes/products.py).
"""
from __future__ import annotations

import re


_CYRILLIC_LETTER = re.compile(r'[а-яА-ЯёЁ]')
_LATIN_ALL_CAPS = re.compile(r'^[A-Z]+$')
_CYR_ALL_CAPS = re.compile(r'^[А-ЯЁ]+$')
_LATIN_ALL_LOWER = re.compile(r'^[a-z]+$')
_CYR_ALL_LOWER = re.compile(r'^[а-яё]+$')

# Консервативная защита коротких капс-аббревиатур.
# Длинные (≥5) — явный крик «КАПС», нормализуем в Title (KAYMAN→Kayman).
# Короткие ≤4 букв могут быть аббревиатурой (WMF, KT, ТТ, НТ, HQ): не трогаем.
# Trade-off: `UNOX` (4) останется как есть — но мёрдж всё равно схлопнет в Unox,
# где такая форма уже есть (1596 товаров). На безопасной стороне.
SHORT_ACRONYM_LEN = 4


def _title_part(part: str) -> str:
    """Первая буква заглавная, остальное в нижний: `кобор` → `Кобор`."""
    if not part:
        return part
    return part[0].upper() + part[1:].lower()


def _is_all_caps_word(w: str) -> bool:
    return bool(_LATIN_ALL_CAPS.match(w) or _CYR_ALL_CAPS.match(w))


def _is_all_lower_word(w: str) -> bool:
    return bool(_LATIN_ALL_LOWER.match(w) or _CYR_ALL_LOWER.match(w))


def _is_mixed_case(w: str) -> bool:
    """True если в слове смесь регистров — `ТверьТоргМаш`, `De Vecchi`, `iPad`."""
    if not w or not w[0].isalpha():
        return False
    has_upper = any(ch.isupper() for ch in w)
    has_lower = any(ch.islower() for ch in w)
    return has_upper and has_lower


def normalize_brand_name(name: str | None) -> str:
    """Нормализованное имя бренда по правилам SEO-аудита 24.11.

    Правила (консервативные, чтобы не ломать бренды при mass-rename):

    1. Пустая/`None` → `''`.
    2. Если в строке есть цифры — весь бренд не трогаем (модельный код:
       `PSF 600 E`, `Roller Grill PSF 600 E`).
    3. Токены обрабатываем по одному (разделитель — пробел). Текст в скобках
       `(...)` и слова с точкой (`S.p.A.`, `DR.COFFEE`) не трогаем — обычно
       аббревиатуры.
    4. **Слово со смесью регистров** (`ТверьТоргМаш`, `De Vecchi`, `iPad`) —
       уже осознанно оформлено, не трогаем.
    5. **Слово целиком капс**:
       - длиной ≥5 (`KAYMAN`, `MECON`, `КОБОР`, `FIORENZATO`) — Title case;
       - короче (`WMF`, `KT`, `ТТ`, `НТ`, `UNOX` 4) — защищаем как аббревиатуру.
    6. **Слово целиком строчное** (`гриль-мастер`, `кобор`) — Title case.
    7. **Дефис внутри слова** — каждая часть обрабатывается по этим же правилам
       (`гриль-мастер` → `Гриль-Мастер`, `Техно-ТТ` → `Техно-ТТ`).
    """
    if not name:
        return ''
    text = str(name).strip()
    if not text:
        return ''
    if any(ch.isdigit() for ch in text):
        return text

    def norm_part(p: str) -> str:
        if not p or not p[0].isalpha():
            # Не слово — скобки, точки, дефис — отдаём как есть
            return p
        if '.' in p:
            return p
        if _is_mixed_case(p):
            return p
        if _is_all_caps_word(p):
            if len(p) <= SHORT_ACRONYM_LEN:
                return p  # защищена аббревиатура
            return _title_part(p)
        if _is_all_lower_word(p):
            return _title_part(p)
        return p

    def norm_token(tok: str) -> str:
        # Текст в скобках не трогаем (`(ТТМ)`, `(HQ)`)
        if tok.startswith('(') and tok.endswith(')'):
            return tok
        # Токен с дефисом — по частям
        if '-' in tok:
            return '-'.join(norm_part(p) for p in tok.split('-'))
        return norm_part(tok)

    tokens = re.split(r'(\s+)', text)
    return ''.join(norm_token(tok) if tok and not tok.isspace() else tok for tok in tokens)
