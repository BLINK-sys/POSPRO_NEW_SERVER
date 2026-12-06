"""Редиректы сайта: явные (таблица url_redirect) + вычисляемые.

Карта редиректов, которую забирает middleware Next (`/api/public/redirect-map`),
собирается из трёх источников:

1. Таблица url_redirect — категории нового дерева, слияния/удаления
   категорий, ручные записи, старые адреса Битрикса. Имеет приоритет.
2. Скрытые товары (is_visible=false, не черновики) → категория товара:
   - 301, если товар снят «навсегда»: все поставщики сказали «не жив»
     по постоянной причине (автомастерские, запчасти, позже MECON);
   - 302 во всех остальных случаях (нет у поставщика, не возят, скрыт
     работником, выключена категория) — товар может вернуться.
3. Выключенные категории (кроме ещё не разобранных новых) → 302 на
   ближайшего включённого предка или на главную.

Цепочки склеиваются при сборке: A→B, B→C отдаётся как A→C; код 301
только если все звенья 301. Петли отбрасываются.
"""
from __future__ import annotations

import re
import threading
import time
from datetime import datetime
from typing import Optional

from sqlalchemy import text

from extensions import db
from models.category import Category
from models.product import Product
from models.product_supplier_status import ProductSupplierStatus
from models.url_redirect import UrlRedirect

# Причины «не жив у поставщика», после которых товар не вернётся → 301.
PERMANENT_REASONS = frozenset({'auto_workshop', 'parts_group', 'mecon_analog'})

REASONS = ('bitrix', 'category_merge', 'category_delete', 'new_tree', 'manual')
MAX_HOPS = 10

_MAP_TTL = 60.0
_map_cache: dict = {'at': 0.0, 'data': None}
_map_lock = threading.Lock()


# ── нормализация путей ──────────────────────────────────────────────────

_HOST_RE = re.compile(r'^https?://[^/]+', re.IGNORECASE)


def normalize_path(raw: Optional[str]) -> Optional[str]:
    """'https://pospro.kz/category/x?y=1' → '/category/x/'. '/' остаётся '/'.
    None, если путь пустой или указывает на файл/API."""
    if raw is None:
        return None
    p = str(raw).strip()
    if not p:
        return None
    p = _HOST_RE.sub('', p)
    p = p.split('#', 1)[0].split('?', 1)[0]
    if not p.startswith('/'):
        p = '/' + p
    p = re.sub(r'/{2,}', '/', p)
    if p.startswith(('/api/', '/_next/', '/admin')):
        return None
    if not p.endswith('/'):
        p += '/'
    return p


def category_path(slug: Optional[str]) -> str:
    return f'/category/{slug}/' if slug else '/'


# ── дерево категорий ────────────────────────────────────────────────────

def _category_tree():
    from services.visibility import compute_hidden_ids
    rows = db.session.query(Category.id, Category.parent_id, Category.show_in_menu,
                            Category.slug, Category.is_new).all()
    parent = {r.id: r.parent_id for r in rows}
    slug = {r.id: r.slug for r in rows}
    is_new = {r.id for r in rows if r.is_new}
    hidden = compute_hidden_ids([(r.id, r.parent_id, r.show_in_menu) for r in rows])
    return parent, slug, is_new, hidden


def _avoid_ids(hidden: frozenset) -> frozenset:
    """Куда не уводим: выключенные + пустые (п.201) — иначе клиент со
    скрытого товара попадает на пустую страницу категории."""
    from services.visibility import empty_category_ids
    return hidden | empty_category_ids()


def _nearest_visible(cid: Optional[int], parent: dict, slug: dict, hidden: frozenset) -> str:
    """Путь ближайшей включённой категории начиная с cid (включительно)."""
    guard = 0
    while cid is not None and guard < 64:
        if cid in slug and cid not in hidden and slug.get(cid):
            return category_path(slug[cid])
        cid = parent.get(cid)
        guard += 1
    return '/'


# ── карта ───────────────────────────────────────────────────────────────

def _build_raw_map() -> dict:
    """{source: [target, code, kind]} до склейки. kind: t=таблица,
    p=скрытый товар, c=выключенная категория."""
    parent, slug, is_new, hidden = _category_tree()
    avoid = _avoid_ids(hidden)
    items: dict[str, list] = {}

    # Выключенные категории (новые нераспознанные — 404, не редиректим)
    for cid in hidden:
        if cid in is_new or not slug.get(cid):
            continue
        items[category_path(slug[cid])] = [_nearest_visible(parent.get(cid), parent, slug, avoid), 302, 'c']

    # Скрытые товары
    prows = db.session.query(Product.id, Product.slug, Product.category_id, Product.hidden_manually) \
        .filter(Product.is_visible.is_(False), Product.is_draft.is_(False), Product.slug.isnot(None)).all()
    statuses: dict[int, list] = {}
    if prows:
        st_rows = db.session.query(ProductSupplierStatus.product_id, ProductSupplierStatus.is_alive,
                                   ProductSupplierStatus.reason) \
            .join(Product, Product.id == ProductSupplierStatus.product_id) \
            .filter(Product.is_visible.is_(False), Product.is_draft.is_(False)).all()
        for pid, alive, reason in st_rows:
            statuses.setdefault(pid, []).append((alive, reason))
    for r in prows:
        if not r.slug:
            continue
        code = 302
        if not r.hidden_manually and r.category_id not in hidden:
            st = statuses.get(r.id) or []
            if st and not any(a for a, _ in st) and all((rsn or '') in PERMANENT_REASONS for _, rsn in st):
                code = 301
        items[f'/product/{r.slug}/'] = [_nearest_visible(r.category_id, parent, slug, avoid), code, 'p']

    # Таблица — приоритет над вычисляемыми. Исключение: редирект удалённой/
    # слитой категории, если категорию с тем же slug потом создали заново —
    # живая страница важнее старой записи.
    live_cat_paths = {category_path(s) for s in slug.values() if s}
    for src, tgt, code, reason in db.session.query(UrlRedirect.source, UrlRedirect.target,
                                                   UrlRedirect.code, UrlRedirect.reason).all():
        if reason in ('category_delete', 'category_merge', 'new_tree') and src in live_cat_paths:
            continue
        items[src] = [tgt, int(code or 301), 't']
    return items


def flatten(items: dict) -> dict:
    """Склеить цепочки и выбросить петли. Не мутирует вход."""
    out = {}
    for src, (tgt, code, kind) in items.items():
        seen = {src}
        final, final_code, hops = tgt, code, 0
        loop = False
        while final in items and hops < MAX_HOPS:
            if final in seen:
                loop = True
                break
            seen.add(final)
            nxt, ncode, _ = items[final]
            if ncode != 301:
                final_code = 302
            final = nxt
            hops += 1
        if loop or final == src or (final in items and hops >= MAX_HOPS):
            continue
        out[src] = [final, final_code, kind]
    return out


def build_redirect_map(force: bool = False) -> dict:
    now = time.monotonic()
    data = _map_cache['data']
    if not force and data is not None and now - _map_cache['at'] < _MAP_TTL:
        return data
    with _map_lock:
        if not force and _map_cache['data'] is not None and time.monotonic() - _map_cache['at'] < _MAP_TTL:
            return _map_cache['data']
        items = flatten(_build_raw_map())
        data = {
            'generated_at': datetime.utcnow().isoformat() + 'Z',
            'count': len(items),
            'items': items,
        }
        _map_cache['data'] = data
        _map_cache['at'] = time.monotonic()
        return data


def invalidate_map_cache() -> None:
    _map_cache['at'] = 0.0


# ── запись ──────────────────────────────────────────────────────────────

class RedirectError(ValueError):
    pass


def _table_target(source: str) -> Optional[str]:
    row = db.session.query(UrlRedirect.target).filter(UrlRedirect.source == source).first()
    return row[0] if row else None


def validate_redirect(source, target, code) -> tuple[str, str]:
    """Проверка без записи в БД → (src, tgt) или RedirectError."""
    src = normalize_path(source)
    tgt = '/' if target == '/' else normalize_path(target)
    if not src or not tgt:
        raise RedirectError('Некорректный адрес')
    if src == '/':
        raise RedirectError('Нельзя перенаправлять главную')
    if src == tgt:
        raise RedirectError('Адрес ведёт сам на себя')
    if code not in (301, 302):
        raise RedirectError('Код должен быть 301 или 302')
    return src, tgt


def upsert_redirect(source: str, target: str, code: int = 301, reason: str = 'manual',
                    note: Optional[str] = None, user_id: Optional[int] = None) -> UrlRedirect:
    """Создать/обновить редирект. Цель сразу доводится до конца цепочки по
    таблице; всё, что вело на source, перевешивается на новую цель."""
    src, tgt = validate_redirect(source, target, code)
    if reason not in REASONS:
        reason = 'manual'

    # довести цель до конца цепочки по таблице
    seen = {src}
    for _ in range(MAX_HOPS):
        if tgt in seen:
            raise RedirectError('Получается петля редиректов')
        nxt = _table_target(tgt)
        if nxt is None:
            break
        seen.add(tgt)
        tgt = nxt
    else:
        raise RedirectError('Слишком длинная цепочка редиректов')

    row = UrlRedirect.query.filter_by(source=src).first()
    if row is None:
        row = UrlRedirect(source=src)
        db.session.add(row)
    row.target = tgt
    row.code = code
    row.reason = reason
    if note is not None:
        row.note = (note or '')[:255] or None
    if user_id is not None:
        row.created_by_user_id = user_id
    db.session.flush()

    # всё, что вело на src, теперь ведёт сразу на tgt
    db.session.execute(text('UPDATE url_redirect SET target = :t WHERE target = :s AND source <> :t'),
                       {'t': tgt, 's': src})
    # самоссылки, которые могли получиться, убрать
    db.session.execute(text('DELETE FROM url_redirect WHERE source = target'))
    invalidate_map_cache()
    return row


def redirect_categories(slugs: list[str], target_path: str, reason: str,
                        user_id: Optional[int] = None) -> int:
    """Редиректы для удалённых/слитых категорий. Ошибки отдельных записей
    не ломают основную операцию."""
    n = 0
    for s in slugs:
        if not s:
            continue
        src = category_path(s)
        if src == target_path:
            continue
        try:
            with db.session.begin_nested():
                upsert_redirect(src, target_path, 301, reason, user_id=user_id)
            n += 1
        except Exception:  # noqa: BLE001
            continue
    return n


def record_hits(hits: dict) -> int:
    """{source: count} от middleware → счётчики (только для строк таблицы)."""
    if not isinstance(hits, dict):
        return 0
    n = 0
    now = datetime.utcnow()
    for src, cnt in list(hits.items())[:500]:
        try:
            c = max(0, min(int(cnt), 100000))
        except (TypeError, ValueError):
            continue
        if not c or not isinstance(src, str) or len(src) > 1024:
            continue
        n += db.session.execute(
            text('UPDATE url_redirect SET hits = hits + :c, last_hit_at = :now WHERE source = :s'),
            {'c': c, 'now': now, 's': src},
        ).rowcount or 0
    return n
