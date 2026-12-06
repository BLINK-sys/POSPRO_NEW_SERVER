"""
Admin API для управления системой алиасов категорий (см.
`services/category_resolver.py`, модель `models/category_alias.py`).

Все endpoints требуют JWT с ролью admin/system.

- GET    /api/admin/category-aliases                     — список с фильтрами
- POST   /api/admin/category-aliases                     — создать вручную
- PUT    /api/admin/category-aliases/<id>                — сменить category_id / needs_review
- DELETE /api/admin/category-aliases/<id>                — удалить
- POST   /api/admin/categories/merge                     — merge двух категорий
- GET    /api/admin/categories/find-similar              — pair-wise fuzzy предложения
"""

from difflib import SequenceMatcher

from flask import Blueprint, request, jsonify
from flask_jwt_extended import jwt_required, get_jwt
from sqlalchemy import func, text

from extensions import db
from models.category import Category
from models.category_alias import CategoryAlias
from models.product import Product


category_aliases_bp = Blueprint('category_aliases', __name__)


def _check_admin():
    jwt_data = get_jwt()
    return jwt_data.get('role') in ('admin', 'system')


def _category_dict(cat):
    return {
        'id': cat.id,
        'name': cat.name,
        'slug': cat.slug,
        'parent_id': cat.parent_id,
    }


def _alias_dict(alias, category=None):
    d = alias.to_dict()
    if category is not None:
        d['category'] = _category_dict(category)
    else:
        # Ленивая догрузка если не передали.
        cat = Category.query.get(alias.category_id)
        d['category'] = _category_dict(cat) if cat else None
    return d


# ============ Алиасы: CRUD ============

@category_aliases_bp.route('/category-aliases', methods=['GET'])
@jwt_required()
def list_aliases():
    if not _check_admin():
        return jsonify({'error': 'Доступ запрещён'}), 403

    q = CategoryAlias.query
    source = request.args.get('source')
    needs_review = request.args.get('needs_review')
    is_auto = request.args.get('is_auto')
    category_id = request.args.get('category_id', type=int)
    search = (request.args.get('q') or '').strip()

    if source:
        if source == 'manual':
            q = q.filter(CategoryAlias.source.is_(None))
        else:
            q = q.filter(CategoryAlias.source == source)
    if needs_review in ('1', 'true', 'yes'):
        q = q.filter(CategoryAlias.needs_review.is_(True))
    if is_auto in ('1', 'true', 'yes'):
        q = q.filter(CategoryAlias.is_auto.is_(True))
    if category_id:
        q = q.filter(CategoryAlias.category_id == category_id)
    if search:
        q = q.filter(func.lower(CategoryAlias.alias_name).like(f'%{search.lower()}%'))

    aliases = q.order_by(CategoryAlias.needs_review.desc(), CategoryAlias.created_at.desc()).limit(500).all()

    # Батчево догружаем категории (чтобы не делать N+1)
    cat_ids = {a.category_id for a in aliases}
    cats_by_id = {c.id: c for c in Category.query.filter(Category.id.in_(cat_ids)).all()} if cat_ids else {}

    return jsonify({
        'items': [_alias_dict(a, cats_by_id.get(a.category_id)) for a in aliases],
        'total': len(aliases),
    })


@category_aliases_bp.route('/category-aliases', methods=['POST'])
@jwt_required()
def create_alias():
    if not _check_admin():
        return jsonify({'error': 'Доступ запрещён'}), 403

    data = request.json or {}
    alias_name = (data.get('alias_name') or '').strip()
    category_id = data.get('category_id')
    source = data.get('source') or None  # 'bio' / 'equip' / None (manual)
    parent_id = data.get('parent_id') or None

    if not alias_name:
        return jsonify({'error': 'alias_name обязателен'}), 400
    if not category_id:
        return jsonify({'error': 'category_id обязателен'}), 400

    cat = Category.query.get(category_id)
    if not cat:
        return jsonify({'error': 'Категория не найдена'}), 404

    # Проверка дубликата (UniqueConstraint, но заранее по-человечески)
    existing = CategoryAlias.query.filter(
        CategoryAlias.source.is_(None) if source is None else CategoryAlias.source == source,
        CategoryAlias.parent_id.is_(None) if parent_id is None else CategoryAlias.parent_id == parent_id,
        func.lower(CategoryAlias.alias_name) == alias_name.lower(),
    ).first()
    if existing:
        return jsonify({'error': 'Такой алиас уже существует', 'existing_id': existing.id}), 409

    alias = CategoryAlias(
        source=source,
        parent_id=parent_id,
        alias_name=alias_name,
        category_id=category_id,
        is_auto=False,
        needs_review=False,
    )
    db.session.add(alias)
    db.session.commit()
    return jsonify(_alias_dict(alias, cat)), 201


@category_aliases_bp.route('/category-aliases/<int:alias_id>', methods=['PUT'])
@jwt_required()
def update_alias(alias_id):
    if not _check_admin():
        return jsonify({'error': 'Доступ запрещён'}), 403

    alias = CategoryAlias.query.get_or_404(alias_id)
    data = request.json or {}

    # Разрешаем менять: category_id (переназначение), needs_review (подтверждение)
    if 'category_id' in data:
        new_cat = Category.query.get(data['category_id'])
        if not new_cat:
            return jsonify({'error': 'Категория не найдена'}), 404
        alias.category_id = new_cat.id
    if 'needs_review' in data:
        alias.needs_review = bool(data['needs_review'])

    db.session.commit()
    return jsonify(_alias_dict(alias))


@category_aliases_bp.route('/category-aliases/<int:alias_id>', methods=['DELETE'])
@jwt_required()
def delete_alias(alias_id):
    if not _check_admin():
        return jsonify({'error': 'Доступ запрещён'}), 403

    alias = CategoryAlias.query.get_or_404(alias_id)
    db.session.delete(alias)
    db.session.commit()
    return jsonify({'success': True})


# ============ Merge категорий ============

def _merge_categories_impl(source_id, target_id):
    """
    Транзакционный merge категории source → target.
    См. `scripts/normalize_categories._merge_pair` — та же логика.
    Возвращает {products_moved, aliases_relinked}.
    """
    src = Category.query.get(source_id)
    tgt = Category.query.get(target_id)
    if src is None or tgt is None:
        raise ValueError('Категория не найдена')
    if src.id == tgt.id:
        raise ValueError('Нельзя смерджить категорию саму в себя')

    # Картинка — до перепривязки
    if not tgt.image_url and src.image_url:
        tgt.image_url = src.image_url
        src.image_url = None

    # Всё, что ссылается на source (товары, дети, алиасы, пути поставщиков,
    # шапка, главная, разделы, страница поиска) → target
    from services.category_merge import move_category_refs
    refs = move_category_refs([source_id], target_id)
    products_moved = refs['products_moved']
    aliases_relinked = refs['aliases_relinked']

    # Старый адрес слитой категории → 301 на target (services/redirects)
    from services.redirects import category_path, redirect_categories
    from services.visibility import current_staff_user_id
    redirect_categories([src.slug], category_path(tgt.slug), 'category_merge', current_staff_user_id())

    db.session.delete(src)
    return {'products_moved': products_moved, 'aliases_relinked': aliases_relinked}


@category_aliases_bp.route('/categories/merge-exact-duplicates', methods=['POST'])
@jwt_required()
def merge_exact_duplicates():
    """
    Автомерж всех групп категорий, где после нормализации `(parent_id,
    LOWER(name))` совпадают у нескольких категорий. Правило выбора
    target'а: **max(products_count), при равенстве min(id)** — товары
    сохраняются на месте, идентификатор остаётся стабильным.

    Всё в одной транзакции. Возвращает статистику: сколько групп
    смерджилось, сколько категорий удалено, сколько товаров / алиасов
    перепривязано.

    Использовать когда админ хочет быстро схлопнуть очевидные дубли
    после нормализации имён (например «ОБОРУДОВАНИЕ КОНДИТЕРСКОЕ» и
    «Оборудование кондитерское» — после нормализации оба
    «Оборудование кондитерское» с разными id). Fuzzy-совпадения
    здесь НЕ трогаются — только точное совпадение имени.
    """
    if not _check_admin():
        return jsonify({'error': 'Доступ запрещён'}), 403

    from collections import defaultdict
    from sqlalchemy import func as _f

    def find_groups():
        cats = Category.query.all()
        groups = defaultdict(list)
        for c in cats:
            key = (c.parent_id, (c.name or '').strip().lower())
            groups[key].append(c)
        return [(k, g) for k, g in groups.items() if len(g) >= 2]

    total_removed = 0
    total_products = 0
    total_aliases = 0
    total_groups = 0
    passes = 0
    MAX_PASSES = 20  # защита от бесконечного цикла (в реальности хватит 2–3)

    try:
        while True:
            duplicate_groups = find_groups()
            if not duplicate_groups:
                break
            passes += 1
            if passes > MAX_PASSES:
                # На всякий случай — не должно случиться, но лучше вернуть частичный
                # результат чем бесконечно крутиться.
                db.session.commit()
                return jsonify({
                    'success': False,
                    'error': f'Merge не сошёлся за {MAX_PASSES} проходов — возможно цикл в parent_id',
                    'groups_merged': total_groups,
                    'categories_removed': total_removed,
                    'products_moved': total_products,
                    'aliases_relinked': total_aliases,
                }), 500

            # Пересчитываем количество товаров на КАЖДОМ проходе — после
            # merge target вбирает товары source, при следующей итерации
            # это важно для выбора target'а.
            counts_rows = db.session.query(Product.category_id, _f.count(Product.id)).group_by(Product.category_id).all()
            counts = {cid: cnt for cid, cnt in counts_rows}

            for _key, group in duplicate_groups:
                group_sorted = sorted(group, key=lambda c: (-counts.get(c.id, 0), c.id))
                target = group_sorted[0]
                sources = group_sorted[1:]
                for src in sources:
                    result = _merge_categories_impl(src.id, target.id)
                    total_products += result['products_moved']
                    total_aliases += result['aliases_relinked']
                    total_removed += 1
                total_groups += 1

            # Flush между проходами, чтобы следующая итерация видела актуальную
            # иерархию (дети смердженных родителей теперь могут стать новыми
            # дубликатами под общим parent'ом).
            db.session.flush()

        db.session.commit()
    except Exception as e:  # noqa: BLE001
        db.session.rollback()
        return jsonify({'error': f'Ошибка при автомерже: {e}'}), 500

    return jsonify({
        'success': True,
        'groups_merged': total_groups,
        'categories_removed': total_removed,
        'products_moved': total_products,
        'aliases_relinked': total_aliases,
        'passes': passes,
    })


@category_aliases_bp.route('/categories/merge', methods=['POST'])
@jwt_required()
def merge_categories():
    if not _check_admin():
        return jsonify({'error': 'Доступ запрещён'}), 403

    data = request.json or {}
    source_id = data.get('source_id') or data.get('from_id')
    target_id = data.get('target_id') or data.get('to_id')

    if not source_id or not target_id:
        return jsonify({'error': 'source_id и target_id обязательны'}), 400

    try:
        result = _merge_categories_impl(source_id, target_id)
        db.session.commit()
        return jsonify({'success': True, **result})
    except ValueError as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 400
    except Exception as e:  # noqa: BLE001
        db.session.rollback()
        return jsonify({'error': f'Ошибка при merge: {e}'}), 500


# ============ Новые категории от синхронизации (таб «Новые категории») ============

def _after_category_change(category_ids):
    """Сбросить кэш скрытых категорий и пересчитать видимость товаров."""
    from services.visibility import invalidate_category_cache, recompute_products_sql
    invalidate_category_cache()
    recompute_products_sql(category_ids)


@category_aliases_bp.route('/categories/new', methods=['GET'])
@jwt_required()
def list_new_categories():
    """Категории, созданные синхронизацией и ещё не разобранные (is_new).
    Плоским списком с путём, числом товаров и именами поставщиков."""
    if not _check_admin():
        return jsonify({'error': 'Доступ запрещён'}), 403
    all_cats = Category.query.all()
    by_id = {c.id: c for c in all_cats}
    new_cats = [c for c in all_cats if c.is_new]
    if not new_cats:
        return jsonify({'success': True, 'categories': []})
    ids = [c.id for c in new_cats]
    counts = dict(db.session.query(Product.category_id, func.count(Product.id))
                  .filter(Product.category_id.in_(ids)).group_by(Product.category_id).all())
    alias_rows = CategoryAlias.query.filter(CategoryAlias.category_id.in_(ids)).all()
    aliases = {}
    for a in alias_rows:
        aliases.setdefault(a.category_id, []).append({'source': a.source, 'name': a.alias_name})

    def path_of(c):
        names, cur, guard = [], c, 0
        while cur is not None and guard < 64:
            names.insert(0, cur.name)
            cur = by_id.get(cur.parent_id)
            guard += 1
        return names

    out = [{
        'id': c.id,
        'name': c.name,
        'slug': c.slug,
        'parent_id': c.parent_id,
        'parent_is_new': bool(by_id[c.parent_id].is_new) if c.parent_id in by_id else False,
        'path': path_of(c),
        'products_count': counts.get(c.id, 0),
        'sources': aliases.get(c.id, []),
    } for c in new_cats]
    out.sort(key=lambda x: x['path'])
    return jsonify({'success': True, 'categories': out})


def _relink_aliases_into(target_id, subtree_ids):
    """Совместимость: см. services.category_merge.relink_aliases_into."""
    from services.category_merge import relink_aliases_into
    return relink_aliases_into(target_id, set(subtree_ids))


@category_aliases_bp.route('/categories/<int:category_id>/merge-into', methods=['POST'])
@jwt_required()
def merge_new_category_into(category_id):
    """Слить новую категорию в существующую.

    Body: {target_id, with_children: bool}
      with_children=true  — вся ветка (категория + все подкатегории) целиком
                            вливается в target: товары → target, алиасы ветки →
                            target, категории ветки удаляются. Следующая
                            синхронизация сразу пойдёт в target.
      with_children=false — только этот узел (как обычный merge): товары и
                            алиасы → target, подкатегории переезжают под target
                            и остаются в табе «Новые» для отдельного решения.
    """
    if not _check_admin():
        return jsonify({'error': 'Доступ запрещён'}), 403
    data = request.json or {}
    target_id = data.get('target_id')
    with_children = bool(data.get('with_children', True))
    src = Category.query.get(category_id)
    tgt = Category.query.get(target_id) if target_id else None
    if src is None or tgt is None:
        return jsonify({'error': 'Категория не найдена'}), 404
    from services.visibility import descendant_ids
    subtree = descendant_ids(src.id)
    if tgt.id in subtree:
        return jsonify({'error': 'Нельзя слить категорию в её же подкатегорию'}), 400
    try:
        if not with_children:
            result = _merge_categories_impl(src.id, tgt.id)
        else:
            if not tgt.image_url and src.image_url:
                tgt.image_url = src.image_url
            from services.category_merge import move_category_refs
            refs = move_category_refs(subtree, tgt.id, move_children=False)
            products_moved = refs['products_moved']
            aliases = refs['aliases_relinked']
            # Адреса всей ветки → 301 на target
            from services.redirects import category_path, redirect_categories
            from services.visibility import current_staff_user_id
            branch_slugs = [sl for (sl,) in db.session.query(Category.slug).filter(Category.id.in_(subtree)).all()]
            redirect_categories(branch_slugs, category_path(tgt.slug), 'category_merge', current_staff_user_id())
            # Удаляем ветку снизу вверх: сначала отвязываем родителей
            db.session.execute(text('UPDATE category SET parent_id = NULL WHERE id = ANY(:ids)'),
                               {'ids': subtree})
            db.session.execute(text('DELETE FROM category WHERE id = ANY(:ids)'), {'ids': subtree})
            result = {'products_moved': products_moved, 'aliases_relinked': aliases,
                      'categories_removed': len(subtree)}
        db.session.flush()
        from services.visibility import descendant_ids as _desc
        _after_category_change(_desc(tgt.id))
        db.session.commit()
        return jsonify({'success': True, **result})
    except ValueError as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 400
    except Exception as e:  # noqa: BLE001
        db.session.rollback()
        return jsonify({'error': f'Ошибка слияния: {e}'}), 500


@category_aliases_bp.route('/categories/<int:category_id>/accept', methods=['POST'])
@jwt_required()
def accept_new_category(category_id):
    """Принять новую категорию как есть: снять метку is_new и включить.
    Body: {with_children: bool, enable: bool (по умолчанию true)}"""
    if not _check_admin():
        return jsonify({'error': 'Доступ запрещён'}), 403
    data = request.json or {}
    with_children = bool(data.get('with_children', True))
    enable = bool(data.get('enable', True))
    cat = Category.query.get(category_id)
    if cat is None:
        return jsonify({'error': 'Категория не найдена'}), 404
    from services.visibility import descendant_ids
    ids = descendant_ids(cat.id) if with_children else [cat.id]
    Category.query.filter(Category.id.in_(ids)).update(
        {Category.is_new: False, Category.show_in_menu: enable}, synchronize_session=False)
    # Родитель-«новый» тоже должен быть включён, иначе ветка останется
    # скрытой через предка.
    db.session.flush()
    _after_category_change(descendant_ids(cat.id))
    db.session.commit()
    return jsonify({'success': True, 'accepted': len(ids)})


@category_aliases_bp.route('/categories/resolve-preview', methods=['POST'])
@jwt_required()
def resolve_preview():
    """Пробный прогон резолвера без записи: куда лягут пути категорий
    поставщика. Body: {source, paths: [["Родитель", "Дочка"], ...]} (до 2000)."""
    if not _check_admin():
        return jsonify({'error': 'Доступ запрещён'}), 403
    data = request.json or {}
    paths = data.get('paths') or []
    if not isinstance(paths, list) or len(paths) > 2000:
        return jsonify({'error': 'paths: список до 2000 путей'}), 400
    from services.category_resolver import preview_resolve_path
    out = [{'path': p, **preview_resolve_path(data.get('source'), p)} for p in paths if isinstance(p, list)]
    return jsonify({'success': True, 'results': out})


def _valid_source_paths(data, limit=2000):
    source = (data.get('source') or '').strip()
    paths = data.get('paths') or []
    if source not in ('bio', 'equip'):
        return None, None, 'source: bio или equip'
    if not isinstance(paths, list) or len(paths) > limit:
        return None, None, f'paths: список до {limit} путей'
    paths = [p for p in paths if isinstance(p, list) and any((x or '').strip() for x in p)]
    return source, paths, None


@category_aliases_bp.route('/categories/resolve-path', methods=['POST'])
@jwt_required()
def resolve_path_batch():
    """Воркеры BIO/Equip: id нашей категории для каждого пути поставщика.

    Body: {source: 'bio'|'equip', paths: [["Родитель", "Дочка"], ...]} (до 2000).
    Тот же резолвер, что при создании товара: полный путь → category_path_alias,
    иначе по уровням; чего нет — создаётся СКРЫТОЙ новой категорией (вкладка
    «Новые категории»). Заменяет старое создание категорий воркерами по паре
    «имя + родитель» (POST /categories/with-image), которое после перестройки
    дерева плодило бы видимые копии старых веток.
    Ответ: {results: [{path, category_id, is_new}]}.
    """
    if not _check_admin():
        return jsonify({'error': 'Доступ запрещён'}), 403
    source, paths, err = _valid_source_paths(request.json or {})
    if err:
        return jsonify({'error': err}), 400
    from services.category_resolver import resolve_category_path
    out = []
    try:
        for p in paths:
            cid = resolve_category_path(source, p)
            out.append({'path': p, 'category_id': cid})
        new_ids = {cid for (cid,) in db.session.query(Category.id).filter(
            Category.id.in_({o['category_id'] for o in out}), Category.is_new.is_(True)).all()} if out else set()
        for o in out:
            o['is_new'] = o['category_id'] in new_ids
        db.session.commit()
    except Exception as e:  # noqa: BLE001
        db.session.rollback()
        return jsonify({'error': f'Ошибка резолва: {e}'}), 500
    return jsonify({'success': True, 'results': out})


@category_aliases_bp.route('/categories/path-aliases/seed', methods=['POST'])
@jwt_required()
def seed_path_aliases():
    """Разово: запомнить полные пути поставщика для уже существующих связей.

    Body: {source, paths, dry_run}. Каждый путь проходит пробный резолв
    (без создания категорий); если весь путь ложится в существующие
    категории — пишем category_path_alias. Пути, которых у нас нет,
    пропускаем — их создаст обычная синхронизация (скрытыми).
    Ответ: {stored, already, unresolved: [...], fuzzy: N}.
    """
    if not _check_admin():
        return jsonify({'error': 'Доступ запрещён'}), 403
    data = request.json or {}
    source, paths, err = _valid_source_paths(data)
    if err:
        return jsonify({'error': err}), 400
    dry_run = bool(data.get('dry_run'))
    from services.category_resolver import preview_resolve_path, remember_path_alias
    stored = already = fuzzy = 0
    unresolved = []
    try:
        for p in paths:
            r = preview_resolve_path(source, p)
            if r.get('status') != 'ok':
                unresolved.append(p)
                continue
            if r.get('via') == 'path':
                already += 1
                continue
            fuzzy += 1 if r.get('fuzzy') else 0
            if not dry_run:
                remember_path_alias(source, p, r['category_id'])
            stored += 1
        if dry_run:
            db.session.rollback()
        else:
            db.session.commit()
    except Exception as e:  # noqa: BLE001
        db.session.rollback()
        return jsonify({'error': f'Ошибка: {e}'}), 500
    return jsonify({'success': True, 'stored': stored, 'already': already,
                    'fuzzy': fuzzy, 'unresolved': unresolved, 'dry_run': dry_run})


# ============ Похожие категории (fuzzy pairs) ============

@category_aliases_bp.route('/categories/find-similar', methods=['GET'])
@jwt_required()
def find_similar():
    """
    Возвращает пары категорий с ratio > threshold (по умолчанию 0.85),
    у которых один и тот же parent_id. По умолчанию — только среди
    сиблингов, чтобы не предлагать мерджить категории из разных веток
    дерева. `threshold` регулируется параметром запроса.

    Пары в результате — по одной (a.id < b.id).
    """
    if not _check_admin():
        return jsonify({'error': 'Доступ запрещён'}), 403

    threshold = request.args.get('threshold', type=float) or 0.85

    cats = Category.query.order_by(Category.parent_id, Category.name).all()
    # Считаем продукты пачкой (для UI — сколько товаров в каждой)
    counts_rows = db.session.query(Product.category_id, func.count(Product.id)).group_by(Product.category_id).all()
    counts = {cid: cnt for cid, cnt in counts_rows}

    # Группируем по parent_id
    by_parent = {}
    for c in cats:
        by_parent.setdefault(c.parent_id, []).append(c)

    pairs = []
    for parent_id, siblings in by_parent.items():
        for i in range(len(siblings)):
            for j in range(i + 1, len(siblings)):
                a, b = siblings[i], siblings[j]
                ratio = SequenceMatcher(None, a.name.lower(), b.name.lower()).ratio()
                if ratio >= threshold:
                    pairs.append({
                        'a': {**_category_dict(a), 'products_count': counts.get(a.id, 0)},
                        'b': {**_category_dict(b), 'products_count': counts.get(b.id, 0)},
                        'ratio': round(ratio, 3),
                        'parent_id': parent_id,
                    })

    pairs.sort(key=lambda p: p['ratio'], reverse=True)
    return jsonify({'items': pairs, 'total': len(pairs), 'threshold': threshold})
