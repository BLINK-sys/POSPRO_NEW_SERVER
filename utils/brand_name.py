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
_LATIN_ALPHA_ONLY = re.compile(r'^[A-Za-z]+$')
_LATIN_ALL_CAPS_NO_DIGIT = re.compile(r'^[A-Z]+$')


def _title_part(part: str) -> str:
    """Первая буква заглавная, остальное в нижний: `кобор` → `Кобор`."""
    if not part:
        return part
    return part[0].upper() + part[1:].lower()


def _title_with_dashes(word: str) -> str:
    """Title-case с сохранением дефисов: `гриль-мастер` → `Гриль-Мастер`."""
    return '-'.join(_title_part(p) for p in word.split('-'))


def _all_letters_cyrillic(text: str) -> bool:
    """True, если хотя бы одна буква есть и все буквы — кириллица.
    Цифры/пробелы/дефисы в тексте не мешают (например «Кобор-123» считаем
    кириллическим, т.к. буквы кириллические).
    """
    has_letter = False
    for ch in text:
        if ch.isalpha():
            has_letter = True
            if not _CYRILLIC_LETTER.match(ch):
                return False
    return has_letter


def normalize_brand_name(name: str | None) -> str:
    """Нормализованное имя бренда по правилам SEO-аудита. См. модуль docstring."""
    if not name:
        return ''
    text = str(name).strip()
    if not text:
        return ''

    # Кириллические бренды — все слова через Title case (сохраняя пробелы и дефисы).
    if _all_letters_cyrillic(text):
        tokens = re.split(r'(\s+)', text)
        return ''.join(_title_with_dashes(tok) if not tok.isspace() else tok for tok in tokens)

    # Если в строке есть цифры — это модельный номер, не трогаем вообще
    # (аудитор прямо так и указал: «менять только слова, целиком набранные
    # капсом и БЕЗ ЦИФР»). Пример: 'PSF 600 E', 'Roller Grill PSF 600 E'.
    if any(ch.isdigit() for ch in text):
        return text

    # Латинские/смешанные без цифр — title только для целиком-капс-слов,
    # остальные (уже в title, со смесью регистров) не трогаем.
    def norm_token(tok: str) -> str:
        if '-' in tok:
            return '-'.join(norm_token(p) for p in tok.split('-'))
        if _LATIN_ALL_CAPS_NO_DIGIT.match(tok):
            return _title_part(tok)
        return tok

    tokens = re.split(r'(\s+)', text)
    return ''.join(norm_token(tok) if not tok.isspace() else tok for tok in tokens)
