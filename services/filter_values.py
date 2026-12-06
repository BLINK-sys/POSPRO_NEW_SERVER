"""Характеристики товара → значения для фильтров (таблица product_filter_value).

У BIO и Equip разные словари характеристик: «НАПРЯЖЕНИЕ» и «Напряжение, В»,
«ДЛИНА/Ширина/ВЫСОТА» и «Размер без упаковки: 1835х500х850». Здесь всё
сводится к одним названиям, чтобы в категории был один фильтр, а не два.

Правила (проверены на выборке 5,7 тыс. товаров прода, 2026-12-06):
  - Equip: ДЛИНА = ширина, Ширина = глубина, ВЫСОТА = высота (92 из 104
    совпали с размерами в названии);
  - BIO: «Размер без упаковки» = ширина × глубина × высота (250 из 304);
  - напряжение 230 → 220, 400 → 380, «400/230» → оба значения;
  - служебное (модель, код, гарантия, вес брутто, упаковка) — не фильтры.

Обновление: rebuild_products() вызывают роуты характеристик после записи;
полная пересборка — scripts/rebuild_filter_values.py.
"""
from __future__ import annotations

import re
from collections import defaultdict
from typing import Iterable, Optional

from extensions import db
from models.characteristic import ProductCharacteristic
from models.characteristics_list import CharacteristicsList
from models.product_filter_value import ProductFilterValue

W, D, H = 'Ширина, мм', 'Глубина, мм', 'Высота, мм'

# lower(ключ) → каноническое имя (+ признак «число»)
ALIASES = {
    'страна': ('Страна', False),
    'страна производства': ('Страна', False),
    'напряжение': ('Напряжение, В', False),
    'напряжение, в': ('Напряжение, В', False),
    'мощность': ('Мощность, кВт', True),
    'мощность, квт': ('Мощность, кВт', True),
    'объем': ('Объём, л', True),
    'объём': ('Объём, л', True),
    'общий объем, л': ('Объём, л', True),
    'общий объём, л': ('Объём, л', True),
    'объем, л': ('Объём, л', True),
    'цвет': ('Цвет', False),
    'тип подключения': ('Питание', False),
    'тип питания': ('Питание', False),
    'вес нетто': ('Вес, кг', True),
    'высота': (H, True),
}
SKIP = {
    'code', 'код', 'модель', 'артикул', 'артикул производителя', 'штрихкод', 'штрих-код', 'ean',
    'гарантия', 'вес брутто', 'размер в упаковке', 'высота в упаковке', 'ширина в упаковке',
    'длина в упаковке', 'глубина в упаковке', 'вес в упаковке', 'объем в упаковке',
    'наименование', 'название', 'описание', 'id',
}
_NUM = re.compile(r'^\s*-?\d+(?:[.,]\d+)?\s*$')
_DIMS = re.compile(r'(\d+(?:[.,]\d+)?)\s*[хxXХ×*]\s*(\d+(?:[.,]\d+)?)\s*[хxXХ×*]\s*(\d+(?:[.,]\d+)?)')
_VOLT = {'230': '220', '240': '220', '400': '380', '415': '380'}
_THOUSANDS = re.compile(r'^\d{1,3}(?: \d{3})+(?:[.,]\d+)?$')
_CODES = re.compile(r'(?<![A-Za-zА-Яа-я])(gn|en)(?=\s?\d)', re.I)
_YES = {'есть': 'Да', 'имеется': 'Да', 'отсутствует': 'Нет'}
# «0», «-» в нечисловых характеристиках — это «нет данных», а не значение
EMPTY_VALUES = {'0', '-', '—', 'нет данных', 'н/д'}


def _num(s) -> Optional[float]:
    try:
        return float(str(s).strip().replace(',', '.'))
    except (TypeError, ValueError):
        return None


def _fmt_num(x: float) -> str:
    return str(int(x)) if float(x).is_integer() else f'{x:.3f}'.rstrip('0').rstrip('.')


def _cap(s: str) -> str:
    s = re.sub(r'\s+', ' ', (s or '').strip())
    if not s:
        return s
    # ВЕСЬ КАПСОМ (Equip) → обычный регистр, но не коды вроде «GN 1/1», «R290»
    if s.isupper() and len(s) > 3 and not re.search(r'\d', s):
        s = s.lower()
    s = s[0].upper() + s[1:]
    s = _CODES.sub(lambda m: m.group(1).upper(), s)   # gn1/1 → GN1/1, en60x40 → EN60x40
    return _YES.get(s.lower(), s)


def normalize(chars: Iterable[tuple[str, str]]) -> list[tuple[str, str, Optional[float]]]:
    """[(key, value)] одного товара → [(key, value, value_num)] без дублей."""
    raw = [((k or '').strip(), (v or '').strip()) for k, v in chars]
    raw = [(k, v) for k, v in raw if k and v]
    low = {k.lower() for k, _ in raw}
    equip_dims = 'длина' in low           # у Equip ДЛИНА/Ширина/ВЫСОТА
    out: dict[tuple[str, str], Optional[float]] = {}

    def put(key: str, value: str, numeric: bool = False):
        value = re.sub(r'\s+', ' ', value.strip())   # в т.ч. неразрывные пробелы
        value = _THOUSANDS.sub(lambda m: m.group(0).replace(' ', ''), value)  # «1 200» → «1200»
        n = _num(value) if numeric or _NUM.match(value) else None
        if numeric and n is None:
            return
        val = _fmt_num(n) if n is not None else _cap(value)
        if val:
            out[(key, val)] = n

    for k, v in raw:
        lk = k.lower()
        if lk in SKIP:
            continue
        if lk == 'размер без упаковки':
            m = _DIMS.search(v)
            if m:
                for key, part in zip((W, D, H), m.groups()):
                    put(key, part, True)
            continue
        if lk == 'длина':
            put(W, v, True)
            continue
        if lk == 'ширина':
            put(D if equip_dims else W, v, True)
            continue
        if lk == 'глубина':
            put(D, v, True)
            continue
        if lk in ALIASES:
            key, numeric = ALIASES[lk]
            if key == 'Напряжение, В':
                for part in re.split(r'[/,;]|\s+и\s+', v):
                    part = part.strip().replace('В', '').replace('V', '').strip()
                    if part:
                        put(key, _VOLT.get(part, part))
                continue
            put(key, v, numeric)
            continue
        put(_cap(k), v)
    return [(k, v, n) for (k, v), n in out.items()]


def rebuild_products(product_ids: Iterable[int]) -> int:
    """Пересобрать значения фильтров для товаров. Не коммитит."""
    ids = sorted({int(i) for i in product_ids if i})
    if not ids:
        return 0
    # product_characteristic.key — id из справочника characteristics_list
    # строкой (как в routes/characteristics.py); без записи в справочнике
    # характеристика не показывается — и в фильтр не идёт.
    names = {cid: name for cid, name in db.session.query(
        CharacteristicsList.id, CharacteristicsList.characteristic_key).all()}
    by = defaultdict(list)
    for k in range(0, len(ids), 5000):
        part = ids[k:k + 5000]
        rows = db.session.query(ProductCharacteristic.product_id, ProductCharacteristic.key,
                                ProductCharacteristic.value) \
            .filter(ProductCharacteristic.product_id.in_(part)).all()
        for pid, key, v in rows:
            try:
                name = names.get(int(key))
            except (TypeError, ValueError):
                name = None
            if name:
                by[pid].append((name, v))
    for k in range(0, len(ids), 5000):
        ProductFilterValue.query.filter(ProductFilterValue.product_id.in_(ids[k:k + 5000])) \
            .delete(synchronize_session=False)
    new = [{'product_id': pid, 'key': k[:255], 'value': v[:255], 'value_num': n}
           for pid in ids for k, v, n in normalize(by.get(pid, []))]
    if new:
        db.session.bulk_insert_mappings(ProductFilterValue, new)
    return len(new)


def safe_rebuild(product_ids: Iterable[int]) -> None:
    """Из роутов: ошибка пересборки не должна ломать запись характеристик."""
    try:
        rebuild_products(product_ids)
        db.session.commit()
    except Exception:  # noqa: BLE001
        db.session.rollback()
