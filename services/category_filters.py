"""Фильтры страницы категории (SEO-ТЗ, CRM #4467 п.210–211).

Те же фильтры, что в поиске (цена, бренд) + наличие + характеристики
товаров этой категории. Счётчики «лесенкой», как в поиске: каждая группа
считается БЕЗ своего фильтра, но С остальными — видно, сколько будет,
если переключиться.

Параметры запроса (все необязательны):
  pmin, pmax          — цена
  brand_ids=1,2       — бренды (несколько)
  stock=in|order      — в наличии (quantity > 0) / под заказ
  ch={"Ключ": ["v1", "v2"]}       — значения характеристик (JSON)
  chr={"Ключ": [min, max]}        — числовой диапазон характеристики (JSON)

Характеристики для фильтров выбираются автоматически по товарам
категории: ключ должен быть заполнен у заметной доли товаров, у него
должно быть больше одного значения, и он не из служебных (артикул,
модель, код…). Числовой ключ с множеством значений → диапазон, иначе —
список значений с галочками.
"""
from __future__ import annotations

import json
from typing import Optional

from sqlalchemy import case, func

from extensions import db
from models.brand import Brand
from models.product_filter_value import ProductFilterValue as PFV
from models.product import Product

# Значения берутся из product_filter_value (services/filter_values.py):
# синонимы BIO/Equip уже сведены, служебные ключи отброшены.
# Порядок: ширина и глубина (общие из ТЗ), затем особые для категории
# (по заполненности), затем прочие общие.
FIRST_KEYS = ['Ширина, мм', 'Глубина, мм']
LAST_KEYS = ['Напряжение, В', 'Питание', 'Мощность, кВт', 'Объём, л', 'Высота, мм', 'Страна', 'Цвет', 'Вес, кг']
MIN_COVERAGE = 0.25      # доля товаров категории, у которых ключ заполнен
MIN_PRODUCTS = 3         # и не меньше стольких товаров
MAX_ENUM_VALUES = 25     # больше значений у нечислового ключа — не фильтр
RANGE_FROM = 13          # числовой ключ с таким числом значений и больше → диапазон
MAX_KEYS = 12            # сколько характеристик показывать

def _to_float(s) -> Optional[float]:
    try:
        return float(str(s).strip().replace(',', '.'))
    except (TypeError, ValueError):
        return None


def parse_filters(args) -> dict:
    def _json(name):
        raw = args.get(name)
        if not raw:
            return {}
        try:
            data = json.loads(raw)
            return data if isinstance(data, dict) else {}
        except (TypeError, ValueError):
            return {}

    brand_ids = []
    for part in (args.get('brand_ids') or '').split(','):
        part = part.strip()
        if part.isdigit():
            brand_ids.append(int(part))
    category_ids = []
    for part in (args.get('category_ids') or '').split(','):
        part = part.strip()
        if part.isdigit():
            category_ids.append(int(part))
    stock = args.get('stock')
    chars = {str(k): [str(v) for v in vals] for k, vals in _json('ch').items()
             if isinstance(vals, list) and vals}
    ranges = {}
    for k, v in _json('chr').items():
        if isinstance(v, list) and len(v) == 2:
            lo, hi = _to_float(v[0]), _to_float(v[1])
            if lo is not None or hi is not None:
                ranges[str(k)] = (lo, hi)
    return {
        'pmin': args.get('pmin', type=float),
        'pmax': args.get('pmax', type=float),
        'brand_ids': brand_ids,
        'category_ids': category_ids,   # страница бренда
        'stock': stock if stock in ('in', 'order') else None,
        'chars': chars,
        'ranges': ranges,
    }


def has_filters(f: dict) -> bool:
    return bool(f['pmin'] is not None or f['pmax'] is not None or f['brand_ids'] or f['stock']
                or f.get('category_ids')
                or f['chars'] or f['ranges'])


def _char_subquery(key: str, values=None, rng=None):
    q = db.session.query(PFV.product_id).filter(PFV.key == key)
    if values is not None:
        q = q.filter(PFV.value.in_(values))
    if rng is not None:
        lo, hi = rng
        if lo is not None:
            q = q.filter(PFV.value_num >= lo)
        if hi is not None:
            q = q.filter(PFV.value_num <= hi)
    return q


def apply_filters(query, f: dict, skip: Optional[str] = None):
    """skip: 'price' | 'brand' | 'stock' | 'ch:<key>' — не применять эту группу."""
    if skip != 'price':
        if f['pmin'] is not None:
            query = query.filter(Product.price >= f['pmin'])
        if f['pmax'] is not None:
            query = query.filter(Product.price <= f['pmax'])
    if skip != 'brand' and f['brand_ids']:
        query = query.filter(Product.brand_id.in_(f['brand_ids']))
    if skip != 'category' and f.get('category_ids'):
        query = query.filter(Product.category_id.in_(f['category_ids']))
    if skip != 'stock' and f['stock']:
        query = query.filter(Product.quantity > 0) if f['stock'] == 'in' else \
            query.filter(func.coalesce(Product.quantity, 0) <= 0)
    for key, vals in f['chars'].items():
        if skip == f'ch:{key}':
            continue
        query = query.filter(Product.id.in_(_char_subquery(key, values=vals)))
    for key, rng in f['ranges'].items():
        if skip == f'ch:{key}':
            continue
        query = query.filter(Product.id.in_(_char_subquery(key, rng=rng)))
    return query


def _ids(query):
    return query.with_entities(Product.id).order_by(None)


def build_facets(base_query, f: dict, with_categories: bool = False) -> dict:
    """base_query — товары категории/бренда (видимость уже учтена), без фильтров.
    with_categories — страница бренда: счётчики по категориям, а
    характеристики — только когда товары сведены к одной категории (общий
    набор характеристик у столов, витрин и ванн одного бренда бессмыслен)."""
    # Цена — без ценового фильтра
    pr = apply_filters(base_query, f, skip='price').with_entities(
        func.min(Product.price), func.max(Product.price)).order_by(None).first()
    # Бренды — без фильтра брендов
    brows = (apply_filters(base_query, f, skip='brand')
             .join(Brand, Brand.id == Product.brand_id)
             .with_entities(Brand.id, Brand.name, func.count(Product.id))
             .group_by(Brand.id, Brand.name).order_by(Brand.name).all())
    # Наличие — без фильтра наличия
    sq = apply_filters(base_query, f, skip='stock').with_entities(
        func.count(case((Product.quantity > 0, 1))),
        func.count(case((func.coalesce(Product.quantity, 0) <= 0, 1))),
    ).order_by(None).first()
    out = {
        'price_min': float(pr[0]) if pr and pr[0] is not None else 0,
        'price_max': float(pr[1]) if pr and pr[1] is not None else 0,
        'brands': [{'id': r[0], 'name': r[1], 'count': r[2]} for r in brows],
        'stock': {'in': int(sq[0] or 0), 'order': int(sq[1] or 0)} if sq else {'in': 0, 'order': 0},
        'characteristics': [],
    }
    if with_categories:
        from models.category import Category
        crows = (apply_filters(base_query, f, skip='category')
                 .join(Category, Category.id == Product.category_id)
                 .with_entities(Category.id, Category.name, Category.parent_id, func.count(Product.id))
                 .group_by(Category.id, Category.name, Category.parent_id)
                 .order_by(func.count(Product.id).desc(), Category.name).all())
        # Для дерева на фронте: путь предков от корня (раздел → категория).
        tree = {c.id: (c.name, c.parent_id) for c in
                db.session.query(Category.id, Category.name, Category.parent_id).all()}

        def ancestors(cid):
            out_path, cur, guard = [], tree.get(cid, (None, None))[1], 0
            while cur is not None and cur in tree and guard < 10:
                out_path.insert(0, {'id': cur, 'name': tree[cur][0]})
                cur = tree[cur][1]
                guard += 1
            return out_path

        out['categories'] = []
        for r in crows:
            path = ancestors(r[0])
            out['categories'].append({
                'id': r[0], 'name': r[1], 'count': r[3], 'path': path,
                # третий уровень без родителя непонятен («Низкотемпературные»)
                'parent_name': path[-1]['name'] if len(path) >= 2 else None,
            })
        cats = f.get('category_ids') or ([crows[0][0]] if len(crows) == 1 else [])
        if len(cats) == 1:
            out['characteristics'] = _char_facets(base_query.filter(Product.category_id == cats[0]), f)
    else:
        out['characteristics'] = _char_facets(base_query, f)
    return out


def _sort_values(vals):
    nums = [_to_float(v) for v in vals]
    if all(n is not None for n in nums):
        return [v for _, v in sorted(zip(nums, vals))]
    return sorted(vals, key=lambda s: s.lower())


def _char_facets(base_query, f: dict) -> list:
    total = _ids(base_query).count()
    if total < MIN_PRODUCTS:
        return []
    base_ids = _ids(base_query).subquery()
    # Какие ключи есть у товаров категории: покрытие, число значений, сколько из них числа
    stats = (db.session.query(PFV.key,
                              func.count(func.distinct(PFV.product_id)),
                              func.count(func.distinct(PFV.value)),
                              func.count(func.distinct(case((PFV.value_num.isnot(None), PFV.value)))))
             .filter(PFV.product_id.in_(db.session.query(base_ids.c.id)))
             .group_by(PFV.key).all())
    chosen = {}
    for key, n_prod, n_vals, n_num in stats:
        if n_vals < 2 or n_prod < max(MIN_PRODUCTS, total * MIN_COVERAGE):
            continue
        numeric = n_num == n_vals
        if numeric and n_vals >= RANGE_FROM:
            kind = 'range'
        elif n_vals <= MAX_ENUM_VALUES:
            kind = 'values'
        else:
            continue
        chosen[key] = (n_prod, kind)
    first = [k for k in FIRST_KEYS if k in chosen]
    last = [k for k in LAST_KEYS if k in chosen]
    middle = sorted((k for k in chosen if k not in FIRST_KEYS and k not in LAST_KEYS),
                    key=lambda k: -chosen[k][0])
    ordered = (first + middle + last)[:MAX_KEYS]
    keys = [(k, chosen[k][1]) for k in ordered]
    # Выбранные пользователем ключи показываем всегда, даже если не прошли отбор
    picked = set(ordered)
    for k in list(f['chars']) + list(f['ranges']):
        if k not in picked:
            keys.append((k, 'range' if k in f['ranges'] else 'values'))
            picked.add(k)

    out = []
    for key, kind in keys:
        scoped = _ids(apply_filters(base_query, f, skip=f'ch:{key}')).subquery()
        cq = db.session.query(PFV).filter(
            PFV.key == key, PFV.product_id.in_(db.session.query(scoped.c.id)))
        if kind == 'range':
            lo, hi = cq.with_entities(func.min(PFV.value_num), func.max(PFV.value_num)).first()
            if lo is None or hi is None or lo == hi:
                continue
            out.append({'key': key, 'type': 'range', 'min': float(lo), 'max': float(hi),
                        'selected': list(f['ranges'].get(key, (None, None)))})
        else:
            rows = (cq.with_entities(PFV.value, func.count(func.distinct(PFV.product_id)))
                    .group_by(PFV.value).all())
            counts = {v: c for v, c in rows if (v or '').strip()}
            # У текстовой характеристики «0» / «-» — это «нет данных», не значение
            if any(_to_float(v) is None for v in counts):
                from services.filter_values import EMPTY_VALUES
                counts = {v: c for v, c in counts.items() if v.strip().lower() not in EMPTY_VALUES}
            for v in f['chars'].get(key, []):
                counts.setdefault(v, 0)
            if len(counts) < 2 and key not in f['chars']:
                continue
            out.append({'key': key, 'type': 'values',
                        'values': [{'value': v, 'count': counts[v]} for v in _sort_values(list(counts))],
                        'selected': f['chars'].get(key, [])})
    return out
