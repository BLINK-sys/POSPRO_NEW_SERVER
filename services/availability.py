"""Статус наличия товара + срок поставки.

Выбор статуса (карточка «Статус наличия товара» в админке):
  1) статус конкретного склада (warehouse_id),
  2) статус поставщика «все склады» (supplier_id, warehouse_id IS NULL),
  3) общий статус (без поставщика).

Срок поставки — только если у выбранного статуса включено «Поступление»:
  срок = N + T, где T — транзит склада к нам (поле «Через сколько дней»),
  N — по состоянию товара у поставщика на этом складе:
    есть остаток → 0; ожидается партия (receipt_date) → дни до даты;
    под заказ со сроком (lead_days) → lead_days; иначе срок неизвестен.
  Если у товара несколько складов — берём самый быстрый.
"""
from __future__ import annotations

import math
from datetime import date, datetime, timedelta
from typing import Iterable, Optional

from extensions import db
from models.product_availability_status import ProductAvailabilityStatus

try:
    from zoneinfo import ZoneInfo
    _TZ = ZoneInfo('Asia/Almaty')
except Exception:  # pragma: no cover
    _TZ = None


def today_local() -> date:
    if _TZ is not None:
        return datetime.now(_TZ).date()
    return (datetime.utcnow() + timedelta(hours=5)).date()


def load_statuses():
    return (ProductAvailabilityStatus.query.filter_by(active=True)
            .order_by(ProductAvailabilityStatus.order).all())


def load_delivery_rows(product_ids: Iterable[int]) -> dict:
    """{product_id: [{warehouse_id, supplier_id, quantity, lead_days, receipt_date, price}]}"""
    ids = list({int(i) for i in product_ids if i})
    if not ids:
        return {}
    rows = db.session.execute(db.text("""
        SELECT pwc.product_id, pwc.warehouse_id, w.supplier_id, pwc.quantity,
               pwc.lead_days, pwc.receipt_date, pwc.calculated_price
        FROM product_warehouse_cost pwc
        JOIN warehouse w ON w.id = pwc.warehouse_id
        WHERE pwc.product_id = ANY(:ids)
        ORDER BY pwc.product_id, w.id
    """), {'ids': ids}).mappings().all()
    out: dict = {}
    for r in rows:
        out.setdefault(r['product_id'], []).append({
            'warehouse_id': r['warehouse_id'],
            'supplier_id': r['supplier_id'],
            'quantity': r['quantity'] or 0,
            'lead_days': r['lead_days'],
            'receipt_date': r['receipt_date'],
            'price': r['calculated_price'],
        })
    return out


def prefetch_delivery_rows(product_ids: Iterable[int]) -> None:
    """Подгрузить строки складов пачкой в кэш запроса (flask.g)."""
    from flask import g
    ids = {int(i) for i in product_ids if i}
    loaded = g.setdefault('_delivery_loaded', set())
    need = ids - loaded
    if not need:
        return
    rows = g.setdefault('_delivery_rows', {})
    rows.update(load_delivery_rows(need))
    loaded.update(need)


def _rows_for(product_id: int) -> list:
    from flask import g, has_app_context
    if not has_app_context():
        return load_delivery_rows([product_id]).get(product_id, [])
    if product_id not in g.get('_delivery_loaded', set()):
        prefetch_delivery_rows([product_id])
    return g.get('_delivery_rows', {}).get(product_id, [])


def _statuses_cached():
    from flask import g, has_app_context
    if not has_app_context():
        return load_statuses()
    if '_availability_statuses' not in g:
        g._availability_statuses = load_statuses()
    return g._availability_statuses


def availability_for(product, statuses=None) -> Optional[dict]:
    """Статус наличия товара с учётом складов и срока поставки.
    Строки складов и статусы берутся из кэша запроса."""
    if statuses is None:
        statuses = _statuses_cached()
    return compute_availability(product, statuses, {product.id: _rows_for(product.id)})


def pick_status(statuses, quantity: int, supplier_id=None, warehouse_id=None):
    q = quantity or 0
    if warehouse_id:
        for s in statuses:
            if s.warehouse_id == warehouse_id and s.check_condition(q):
                return s
    if supplier_id:
        for s in statuses:
            if s.supplier_id == supplier_id and s.warehouse_id is None and s.check_condition(q):
                return s
    for s in statuses:
        if s.supplier_id is None and s.warehouse_id is None and s.check_condition(q):
            return s
    return None


def lead_n(row: dict) -> Optional[int]:
    """N дней по состоянию у поставщика, None — срок неизвестен."""
    if (row.get('quantity') or 0) > 0:
        return 0
    rd = row.get('receipt_date')
    if rd:
        if isinstance(rd, str):
            try:
                rd = date.fromisoformat(rd[:10])
            except ValueError:
                rd = None
        if rd:
            return max(0, (rd - today_local()).days)
    ld = row.get('lead_days')
    if ld and ld > 0:
        return int(ld)
    return None


def _plural_days(n: int) -> str:
    n = abs(n) % 100
    if 11 <= n <= 14:
        return 'дней'
    n %= 10
    if n == 1:
        return 'день'
    if 2 <= n <= 4:
        return 'дня'
    return 'дней'


def delivery_label(status, total: Optional[int]) -> str:
    """Текст бейджика по формату статуса. total=None → срок неизвестен."""
    name = status.status_name
    if total is None:
        return f'{name}, срок уточнит менеджер'
    if (status.delivery_format or 'range') == 'date':
        d = today_local() + timedelta(days=total)
        return f'{name} — {d.strftime("%d.%m.%Y")}'
    if total <= 0:
        return name
    hi = math.ceil(total * 1.3)
    if hi <= total:
        return f'{name}, {total} {_plural_days(total)}'
    return f'{name}, {total}–{hi} {_plural_days(hi)}'


def _with_delivery(status, total: Optional[int], known: bool) -> dict:
    d = status.to_public_dict()
    if status.is_arrival_status:
        d['delivery_known'] = known
        d['delivery_total_days'] = total if known else None
        d['delivery_label'] = delivery_label(status, total if known else None)
    return d


def compute_availability(product, statuses, rows_map: Optional[dict] = None) -> Optional[dict]:
    """Публичный dict статуса наличия для товара (+ срок поставки)."""
    qty = product.quantity or 0
    rows = (rows_map or {}).get(product.id) or []

    if not rows:
        s = pick_status(statuses, qty, product.supplier_id, None)
        if s is None:
            return None
        # Складов нет — состояние у поставщика неизвестно.
        return _with_delivery(s, None, False)

    if qty > 0:
        # В наличии: склад-победитель (с остатком и текущей ценой товара).
        in_stock = [r for r in rows if r['quantity'] > 0]
        win = next((r for r in in_stock if r['price'] is not None and r['price'] == product.price), None) \
            or (in_stock[0] if in_stock else rows[0])
        s = pick_status(statuses, qty, win['supplier_id'], win['warehouse_id'])
        if s is None:
            return None
        return _with_delivery(s, int(s.arrival_days or 0) if s.is_arrival_status else None, True)

    # Под заказ: перебираем склады, берём самый быстрый срок среди статусов
    # с «Поступлением»; при отсутствии таких — обычный статус склада с
    # минимальной ценой (как раньше).
    best = None  # (total, status)
    unknown_status = None
    for r in rows:
        s = pick_status(statuses, qty, r['supplier_id'], r['warehouse_id'])
        if s is None or not s.is_arrival_status:
            continue
        n = lead_n(r)
        if n is None:
            unknown_status = unknown_status or s
            continue
        total = n + int(s.arrival_days or 0)
        if best is None or total < best[0]:
            best = (total, s)
    if best is not None:
        return _with_delivery(best[1], best[0], True)
    if unknown_status is not None:
        return _with_delivery(unknown_status, None, False)

    priced = [r for r in rows if r['price'] is not None]
    base = min(priced, key=lambda r: r['price']) if priced else rows[0]
    s = pick_status(statuses, qty, base['supplier_id'], base['warehouse_id']) \
        or pick_status(statuses, qty, product.supplier_id, None)
    return _with_delivery(s, None, False) if s is not None else None
