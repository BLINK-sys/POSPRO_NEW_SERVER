"""Итоговая видимость товара и категорий.

is_visible товара — производное поле. Его нельзя писать напрямую, только
через apply_visibility()/recompute_*. Входы:

1. hidden_manually — скрыт работником (кем/когда). Автоматика не трогает.
2. категория выключена — сама категория или любой предок (show_in_menu=false).
3. auto_visible — мнение автоматики: жив ли товар хотя бы у одного
   поставщика (product_supplier_status) либо, для старых путей записи,
   последнее значение is_visible от воркера.

Правило: скрыт руками → скрыт; категория выключена → скрыт;
иначе виден, если auto_visible.
"""
from __future__ import annotations

import time
from datetime import datetime
from typing import Iterable, Optional

from flask import request
from flask_jwt_extended import get_jwt, get_jwt_identity, verify_jwt_in_request

from extensions import db
from models.category import Category
from models.product import Product
from models.product_supplier_status import ProductSupplierStatus

# Заголовок, которым админка (server actions Next) помечает ручное
# изменение видимости. Воркеры его не шлют → их записи = автоматика.
MANUAL_HEADER = 'X-Visibility-Source'

_CACHE_TTL = 30.0
_hidden_cache: dict = {'at': 0.0, 'ids': frozenset()}


# ── категории ───────────────────────────────────────────────────────────

def hidden_category_ids(force: bool = False) -> frozenset:
    """id категорий, скрытых самих по себе или через любого предка.
    Кэш 30 сек на процесс; изменения категорий сбрасывают его явно."""
    now = time.monotonic()
    if not force and now - _hidden_cache['at'] < _CACHE_TTL:
        return _hidden_cache['ids']
    rows = db.session.query(Category.id, Category.parent_id, Category.show_in_menu).all()
    ids = compute_hidden_ids(rows)
    _hidden_cache['at'] = now
    _hidden_cache['ids'] = ids
    return ids


def compute_hidden_ids(rows) -> frozenset:
    """rows: [(id, parent_id, show_in_menu)] → скрытые сами или через предка."""
    parent = {cid: pid for cid, pid, _ in rows}
    own_hidden = {cid for cid, _, shown in rows if shown is False}
    memo: dict[int, bool] = {}

    def is_hidden(cid: int) -> bool:
        path: list[int] = []
        cur: Optional[int] = cid
        res = False
        while cur is not None:
            if cur in memo:
                res = memo[cur]
                break
            path.append(cur)
            if cur in own_hidden:
                res = True
                break
            if len(path) > 64:  # защита от цикла в parent_id
                break
            cur = parent.get(cur)
        for c in path:
            memo[c] = res
        return res

    return frozenset(cid for cid, _, _ in rows if is_hidden(cid))


def invalidate_category_cache() -> None:
    _hidden_cache['at'] = 0.0
    _empty_cache['at'] = 0.0


# Пустые категории (п.201): ни одного видимого товара во всём поддереве.
# Сами категории не выключаются — гостю и Google их не показываем в меню и
# карте сайта, страница отдаётся с noindex; сотрудник видит всё. Пустота
# меняется после каждой синхронизации поставщиков, поэтому только кэш.
_EMPTY_TTL = 300.0
_empty_cache: dict = {'at': 0.0, 'ids': frozenset()}


def compute_empty_ids(rows, nonempty_leaf_ids) -> frozenset:
    """rows: [(id, parent_id)]; nonempty_leaf_ids — категории, где лежит хотя
    бы один видимый товар. Непустая категория делает непустыми всех предков."""
    parent = {cid: pid for cid, pid in rows}
    nonempty: set[int] = set()
    for cid in nonempty_leaf_ids:
        guard = 0
        while cid is not None and cid not in nonempty and guard < 64:
            nonempty.add(cid)
            cid = parent.get(cid)
            guard += 1
    return frozenset(cid for cid, _ in rows if cid not in nonempty)


def empty_category_ids(force: bool = False) -> frozenset:
    """id категорий без видимых товаров в поддереве. Кэш 5 мин на процесс.
    is_draft не учитываем — страница категории показывает гостю все видимые."""
    now = time.monotonic()
    if not force and now - _empty_cache['at'] < _EMPTY_TTL:
        return _empty_cache['ids']
    rows = db.session.query(Category.id, Category.parent_id).all()
    leaf = [cid for (cid,) in db.session.query(Product.category_id)
            .filter(Product.is_visible.is_(True), Product.category_id.isnot(None))
            .distinct().all()]
    ids = compute_empty_ids(rows, leaf)
    _empty_cache['at'] = now
    _empty_cache['ids'] = ids
    return ids


def public_hidden_category_ids() -> frozenset:
    """Что не показываем гостю и Google: выключенные + пустые."""
    return hidden_category_ids() | empty_category_ids()


def descendant_ids(root_id: int) -> list[int]:
    """root_id + все потомки."""
    rows = db.session.query(Category.id, Category.parent_id).all()
    children: dict[Optional[int], list[int]] = {}
    for cid, pid in rows:
        children.setdefault(pid, []).append(cid)
    out, stack = [], [root_id]
    seen = set()
    while stack:
        cur = stack.pop()
        if cur in seen:
            continue
        seen.add(cur)
        out.append(cur)
        stack.extend(children.get(cur, []))
    return out


# ── товары ──────────────────────────────────────────────────────────────

def category_hidden_fresh(category_id: Optional[int]) -> bool:
    """Скрыта ли категория (сама или предок) — свежим запросом в текущей
    транзакции. Для ЗАПИСИ товара кэш нельзя: он у каждого процесса
    gunicorn свой (30 сек), а синхронизация шлёт товары параллельно —
    товар в только что созданной скрытой категории стал бы видимым."""
    if not category_id:
        return False
    row = db.session.execute(db.text("""
        WITH RECURSIVE up AS (
            SELECT id, parent_id, show_in_menu, 0 AS depth FROM category WHERE id = :cid
            UNION ALL
            SELECT c.id, c.parent_id, c.show_in_menu, up.depth + 1
            FROM category c JOIN up ON c.id = up.parent_id
            WHERE up.depth < 64
        )
        SELECT COALESCE(bool_or(NOT show_in_menu), FALSE) FROM up
    """), {'cid': int(category_id)}).first()
    return bool(row[0]) if row else False


def _category_hidden(product: Product, hidden_cats: Optional[frozenset]) -> bool:
    if not product.category_id:
        return False
    if hidden_cats is None:
        return category_hidden_fresh(product.category_id)
    return product.category_id in hidden_cats


def derive_visible(product: Product, hidden_cats: Optional[frozenset] = None) -> bool:
    if product.hidden_manually:
        return False
    if _category_hidden(product, hidden_cats):
        return False
    return bool(product.auto_visible if product.auto_visible is not None else True)


def visibility_reason(product: Product, hidden_cats: Optional[frozenset] = None) -> Optional[str]:
    """Почему товар скрыт: 'manual' | 'category' | 'suppliers' | None (виден)."""
    if product.hidden_manually:
        return 'manual'
    if _category_hidden(product, hidden_cats):
        return 'category'
    if product.auto_visible is False:
        return 'suppliers'
    return None


def apply_visibility(product: Product, hidden_cats: Optional[frozenset] = None) -> bool:
    product.is_visible = derive_visible(product, hidden_cats)
    return product.is_visible


def recompute_products_sql(category_ids: Optional[Iterable[int]] = None) -> int:
    """Массовый пересчёт is_visible одним UPDATE. Без category_ids — все товары."""
    hidden = list(hidden_category_ids(force=True))
    sql = """
        UPDATE product SET is_visible = (
            NOT hidden_manually
            AND COALESCE(auto_visible, TRUE)
            AND NOT (category_id IS NOT NULL AND category_id = ANY(:hidden))
        )
    """
    params = {'hidden': hidden or [-1]}
    if category_ids is not None:
        ids = list(category_ids)
        if not ids:
            return 0
        sql += " WHERE category_id = ANY(:ids)"
        params['ids'] = ids
    res = db.session.execute(db.text(sql), params)
    return res.rowcount or 0


def recompute_products_by_ids(product_ids: Iterable[int]) -> None:
    ids = list({int(i) for i in product_ids})
    if not ids:
        return
    hidden = list(hidden_category_ids(force=True))
    db.session.execute(db.text("""
        UPDATE product SET is_visible = (
            NOT hidden_manually
            AND COALESCE(auto_visible, TRUE)
            AND NOT (category_id IS NOT NULL AND category_id = ANY(:hidden))
        ) WHERE id = ANY(:ids)
    """), {'ids': ids, 'hidden': hidden or [-1]})


def recompute_auto_from_suppliers(product_ids: Iterable[int]) -> None:
    """auto_visible = жив хотя бы у одного поставщика (если есть строки статусов)."""
    ids = list({int(i) for i in product_ids})
    if not ids:
        return
    db.session.execute(db.text("""
        UPDATE product p SET auto_visible = s.any_alive
        FROM (
            SELECT product_id, bool_or(is_alive) AS any_alive
            FROM product_supplier_status
            WHERE product_id = ANY(:ids)
            GROUP BY product_id
        ) s
        WHERE p.id = s.product_id
    """), {'ids': ids})
    hidden = list(hidden_category_ids(force=True))
    db.session.execute(db.text("""
        UPDATE product SET is_visible = (
            NOT hidden_manually
            AND COALESCE(auto_visible, TRUE)
            AND NOT (category_id IS NOT NULL AND category_id = ANY(:hidden))
        ) WHERE id = ANY(:ids)
    """), {'ids': ids, 'hidden': hidden or [-1]})


def upsert_supplier_statuses(supplier_id: int, items: list[dict]) -> int:
    """items: [{product_id, alive, reason}] от воркера одного поставщика."""
    now = datetime.utcnow()
    touched = []
    for it in items:
        pid = it.get('product_id')
        if not pid:
            continue
        pid = int(pid)
        row = ProductSupplierStatus.query.get((pid, supplier_id))
        if row is None:
            row = ProductSupplierStatus(product_id=pid, supplier_id=supplier_id)
            db.session.add(row)
        row.is_alive = bool(it.get('alive', True))
        row.reason = (it.get('reason') or None)
        row.updated_at = now
        touched.append(pid)
    db.session.flush()
    recompute_auto_from_suppliers(touched)
    return len(touched)


# ── кто меняет видимость ────────────────────────────────────────────────

def current_staff_user_id() -> Optional[int]:
    """id сотрудника из JWT (admin/system), иначе None."""
    try:
        verify_jwt_in_request(optional=True)
        claims = get_jwt() or {}
        if claims.get('role') in ('admin', 'system'):
            ident = get_jwt_identity()
            return int(ident) if ident is not None else None
    except Exception:
        pass
    return None


def is_manual_request() -> bool:
    """Ручное изменение = заголовок от админки + JWT сотрудника."""
    try:
        src = (request.headers.get(MANUAL_HEADER) or '').strip().lower()
    except RuntimeError:
        return False
    return src == 'manual' and current_staff_user_id() is not None


def set_requested_visibility(product: Product, requested: bool, manual: bool) -> None:
    """Обработать желаемое is_visible из PUT/POST.

    manual=True (сотрудник в админке):
      - скрыть → hidden_manually (+кем/когда);
      - показать → снять ручное скрытие и поднять auto_visible.
      Срабатывает только если значение реально меняется относительно
      текущей итоговой видимости — форма редактирования шлёт is_visible
      при каждом сохранении, и «пересохранить скрытый автоматикой товар»
      не должно превращать его в «скрыт работником».
    manual=False (воркеры/легаси): пишет только auto_visible.
    """
    requested = bool(requested)
    if manual:
        if requested == bool(product.is_visible):
            return
        if requested:
            product.hidden_manually = False
            product.hidden_by_user_id = None
            product.hidden_at = None
            product.auto_visible = True
        else:
            product.hidden_manually = True
            product.hidden_by_user_id = current_staff_user_id()
            product.hidden_at = datetime.utcnow()
    else:
        product.auto_visible = requested


def _staff_brief(uid: int) -> Optional[dict]:
    """{id, name} сотрудника, с кэшем на время запроса (списки до 200 товаров)."""
    from flask import g, has_app_context
    cache = None
    if has_app_context():
        cache = g.setdefault('_staff_brief_cache', {})
        if uid in cache:
            return cache[uid]
    from models.systemuser import SystemUser
    u = SystemUser.query.get(uid)
    brief = {'id': u.id, 'name': u.full_name or u.email} if u is not None else None
    if cache is not None:
        cache[uid] = brief
    return brief


def visibility_info(product: Product, hidden_cats: Optional[frozenset] = None) -> dict:
    """Поля для админки: почему скрыт и кем."""
    by = None
    if product.hidden_by_user_id:
        by = _staff_brief(product.hidden_by_user_id)
    return {
        'hidden_manually': bool(product.hidden_manually),
        'hidden_by': by,
        'hidden_at': product.hidden_at.isoformat() if product.hidden_at else None,
        'auto_visible': bool(product.auto_visible) if product.auto_visible is not None else True,
        'visibility_reason': visibility_reason(product, hidden_cats),
    }
