"""Редиректы (см. services/redirects.py).

Публичные (/api):
- GET  /public/redirect-map   — карта для middleware Next {items: {src: [tgt, code, kind]}}
- POST /public/redirect-hits  — счётчики переходов от middleware {hits: {src: n}}

Админка (/api/admin, роль admin/system):
- GET    /redirects               — таблица (q, reason, page, per_page)
- POST   /redirects               — создать/обновить {source, target, code, note}
- PUT    /redirects/<id>          — изменить target/code/note
- DELETE /redirects/<id>
- POST   /redirects/bulk          — {items:[{source,target,code,reason,note}], dry_run}
- GET    /redirects/computed      — вычисляемые (kind=p|c, code, q, page)
"""
from flask import Blueprint, jsonify, request
from flask_jwt_extended import get_jwt, jwt_required
from sqlalchemy import or_

from extensions import db
from models.url_redirect import UrlRedirect
from services.redirects import (
    REASONS, RedirectError, build_redirect_map, invalidate_map_cache,
    normalize_path, record_hits, upsert_redirect, validate_redirect,
)
from services.visibility import current_staff_user_id

public_redirects_bp = Blueprint('public_redirects', __name__)
admin_redirects_bp = Blueprint('admin_redirects', __name__)


# ── публичные ──────────────────────────────────────────────────────────

@public_redirects_bp.route('/public/redirect-map', methods=['GET'])
def redirect_map():
    data = build_redirect_map()
    resp = jsonify(data)
    resp.headers['Cache-Control'] = 'no-store'
    return resp


@public_redirects_bp.route('/public/redirect-hits', methods=['POST'])
def redirect_hits():
    data = request.get_json(silent=True) or {}
    n = record_hits(data.get('hits') or {})
    db.session.commit()
    return jsonify({'success': True, 'updated': n})


# ── админка ─────────────────────────────────────────────────────────────

def _check_admin():
    return (get_jwt() or {}).get('role') in ('admin', 'system')


def _int(v, default, lo, hi):
    try:
        return max(lo, min(int(v), hi))
    except (TypeError, ValueError):
        return default


@admin_redirects_bp.route('/redirects', methods=['GET'])
@jwt_required()
def list_redirects():
    if not _check_admin():
        return jsonify({'error': 'Доступ запрещён'}), 403
    q = (request.args.get('q') or '').strip()
    reason = (request.args.get('reason') or '').strip()
    page = _int(request.args.get('page'), 1, 1, 100000)
    per_page = _int(request.args.get('per_page'), 50, 1, 500)
    query = UrlRedirect.query
    if q:
        like = f'%{q}%'
        query = query.filter(or_(UrlRedirect.source.ilike(like), UrlRedirect.target.ilike(like)))
    if reason in REASONS:
        query = query.filter(UrlRedirect.reason == reason)
    total = query.count()
    rows = query.order_by(UrlRedirect.created_at.desc(), UrlRedirect.id.desc()) \
        .offset((page - 1) * per_page).limit(per_page).all()
    counts = dict(db.session.query(UrlRedirect.reason, db.func.count(UrlRedirect.id))
                  .group_by(UrlRedirect.reason).all())
    return jsonify({'success': True, 'items': [r.to_dict() for r in rows], 'total': total,
                    'page': page, 'per_page': per_page, 'reason_counts': counts})


@admin_redirects_bp.route('/redirects', methods=['POST'])
@jwt_required()
def create_redirect():
    if not _check_admin():
        return jsonify({'error': 'Доступ запрещён'}), 403
    d = request.get_json(silent=True) or {}
    try:
        row = upsert_redirect(d.get('source'), d.get('target'), _int(d.get('code'), 301, 0, 999),
                              d.get('reason') or 'manual', d.get('note'), current_staff_user_id())
        db.session.commit()
        return jsonify({'success': True, 'item': row.to_dict()})
    except RedirectError as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 400


@admin_redirects_bp.route('/redirects/<int:rid>', methods=['PUT'])
@jwt_required()
def update_redirect(rid):
    if not _check_admin():
        return jsonify({'error': 'Доступ запрещён'}), 403
    row = UrlRedirect.query.get(rid)
    if row is None:
        return jsonify({'error': 'Редирект не найден'}), 404
    d = request.get_json(silent=True) or {}
    try:
        row = upsert_redirect(row.source, d.get('target', row.target),
                              _int(d.get('code', row.code), 301, 0, 999), row.reason,
                              d.get('note', row.note))
        db.session.commit()
        return jsonify({'success': True, 'item': row.to_dict()})
    except RedirectError as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 400


@admin_redirects_bp.route('/redirects/<int:rid>', methods=['DELETE'])
@jwt_required()
def delete_redirect(rid):
    if not _check_admin():
        return jsonify({'error': 'Доступ запрещён'}), 403
    row = UrlRedirect.query.get(rid)
    if row is None:
        return jsonify({'error': 'Редирект не найден'}), 404
    db.session.delete(row)
    db.session.commit()
    invalidate_map_cache()
    return jsonify({'success': True})


@admin_redirects_bp.route('/redirects/bulk', methods=['POST'])
@jwt_required()
def bulk_redirects():
    """Массовая запись (скрипты нового дерева, импорт Битрикса).
    dry_run=true — только проверка, в базу ничего не пишется."""
    if not _check_admin():
        return jsonify({'error': 'Доступ запрещён'}), 403
    d = request.get_json(silent=True) or {}
    items = d.get('items') or []
    if not isinstance(items, list) or len(items) > 5000:
        return jsonify({'error': 'items: список до 5000 записей'}), 400
    dry_run = bool(d.get('dry_run'))
    uid = current_staff_user_id()
    ok, errors = 0, []
    for i, it in enumerate(items):
        code = _int(it.get('code'), 301, 0, 999)
        try:
            if dry_run:
                # только проверка, без записи (петли с таблицей не ловит)
                validate_redirect(it.get('source'), it.get('target'), code)
            else:
                with db.session.begin_nested():
                    upsert_redirect(it.get('source'), it.get('target'), code,
                                    it.get('reason') or 'manual', it.get('note'), uid)
            ok += 1
        except RedirectError as e:
            errors.append({'index': i, 'source': it.get('source'), 'error': str(e)})
    if not dry_run:
        db.session.commit()
        invalidate_map_cache()
    return jsonify({'success': True, 'dry_run': dry_run, 'ok': ok, 'errors': errors[:200],
                    'errors_total': len(errors)})


@admin_redirects_bp.route('/redirects/computed', methods=['GET'])
@jwt_required()
def computed_redirects():
    """Вычисляемые редиректы (скрытые товары, выключенные категории) — только просмотр."""
    if not _check_admin():
        return jsonify({'error': 'Доступ запрещён'}), 403
    kind = (request.args.get('kind') or '').strip()
    code = _int(request.args.get('code'), 0, 0, 999)
    q = (request.args.get('q') or '').strip().lower()
    page = _int(request.args.get('page'), 1, 1, 100000)
    per_page = _int(request.args.get('per_page'), 50, 1, 500)
    data = build_redirect_map()
    rows = [{'source': s, 'target': t, 'code': c, 'kind': k}
            for s, (t, c, k) in data['items'].items() if k in ('p', 'c')]
    summary = {
        'products_301': sum(1 for r in rows if r['kind'] == 'p' and r['code'] == 301),
        'products_302': sum(1 for r in rows if r['kind'] == 'p' and r['code'] == 302),
        'categories': sum(1 for r in rows if r['kind'] == 'c'),
    }
    if kind in ('p', 'c'):
        rows = [r for r in rows if r['kind'] == kind]
    if code in (301, 302):
        rows = [r for r in rows if r['code'] == code]
    if q:
        rows = [r for r in rows if q in r['source'].lower() or q in r['target'].lower()]
    rows.sort(key=lambda r: r['source'])
    total = len(rows)
    return jsonify({'success': True, 'items': rows[(page - 1) * per_page: page * per_page],
                    'total': total, 'page': page, 'per_page': per_page, 'summary': summary,
                    'generated_at': data['generated_at']})


@admin_redirects_bp.route('/redirects/check', methods=['GET'])
@jwt_required()
def check_redirect():
    """Что получит гость по адресу (для проверки из админки)."""
    if not _check_admin():
        return jsonify({'error': 'Доступ запрещён'}), 403
    path = normalize_path(request.args.get('path'))
    if not path:
        return jsonify({'error': 'Некорректный адрес'}), 400
    hit = build_redirect_map(force=True)['items'].get(path)
    return jsonify({'success': True, 'path': path,
                    'redirect': {'target': hit[0], 'code': hit[1], 'kind': hit[2]} if hit else None})
