import os
from datetime import datetime

from flask import Blueprint, request, jsonify, current_app
from werkzeug.utils import secure_filename

from sqlalchemy import func

from extensions import db
from models.category import Category
from utils.category_normalize import normalize_name

categories_bp = Blueprint('categories', __name__)


def ensure_unique_category_slug(desired, exclude_id=None):
    """
    Возвращает уникальный slug для категории. Если `desired` уже занят —
    добавляет суффикс `-2`, `-3`, ... пока не освободится. exclude_id
    нужен при PUT, чтобы не считать «занятой» саму себя.

    UI отдаёт сгенерированный из имени slug; пользователь не должен
    видеть ошибку при коллизии (например «насосы» в двух разных корнях
    каталога) — бэкенд сам подберёт уникальный.
    """
    base = (desired or '').strip()
    if not base:
        return base

    candidate = base
    n = 2
    while True:
        q = Category.query.filter_by(slug=candidate)
        if exclude_id is not None:
            q = q.filter(Category.id != exclude_id)
        if not q.first():
            return candidate
        candidate = f"{base}-{n}"
        n += 1


@categories_bp.route('/', methods=['GET'])
def get_categories():
    from sqlalchemy import func as _f
    from models.product import Product

    categories = Category.query.order_by(Category.parent_id, Category.order).all()

    # Батчево — сколько товаров в каждой категории (для админ-UI сортировки).
    counts = dict(
        db.session.query(Product.category_id, _f.count(Product.id))
        .group_by(Product.category_id).all()
    )

    return jsonify([{
        'id': c.id,
        'name': c.name,
        'slug': c.slug,
        'description': c.description,
        'image_url': c.image_url,
        'parent_id': c.parent_id,
        'order': c.order,
        'show_in_menu': c.show_in_menu,
        'is_new': bool(c.is_new),
        'products_count': counts.get(c.id, 0),
    } for c in categories])


@categories_bp.route('/<int:category_id>', methods=['GET'])
def get_category(category_id):
    category = Category.query.get_or_404(category_id)
    return jsonify(category.to_dict())


@categories_bp.route('/with-image', methods=['POST'])
def create_category_with_image():
    name = request.form.get('name')
    slug = request.form.get('slug')
    description = request.form.get('description')
    parent_id = request.form.get('parent_id')
    file = request.files.get('file')

    # Проверка обязательных полей
    if not name or not slug:
        return jsonify({'error': 'name and slug are required'}), 400

    # Нормализуем имя ДО поиска дубликата: «ВЕСЫ БЫТОВЫЕ» и «Весы бытовые»
    # должны считаться одной и той же категорией. Иначе внешние импорты
    # (Equip шлёт КАПСОМ) плодят дубликаты рядом с уже существующими.
    name = normalize_name(name) or name
    parent_id_norm = int(parent_id) if parent_id else None

    # Если категория (name, parent_id) уже существует — возвращаем её,
    # не создаём копию. Сравнение case-insensitively по name.
    existing = (
        Category.query
        .filter(func.lower(Category.name) == name.lower())
        .filter(
            Category.parent_id.is_(None) if parent_id_norm is None
            else Category.parent_id == parent_id_norm
        )
        .first()
    )
    if existing is not None:
        return jsonify({
            'id': existing.id,
            'name': existing.name,
            'slug': existing.slug,
            'description': existing.description,
            'image_url': existing.image_url,
            'parent_id': existing.parent_id,
            'order': existing.order,
            'show_in_menu': existing.show_in_menu,
            'deduplicated': True,
        }), 200

    # slug должен быть уникальным (роутинг /category/{slug} однозначен только
    # при уникальности). Если приходит занятый — тихо добавляем суффикс
    # `-2`, `-3` и т.д., чтобы юзер не получал ошибку. Финальный slug
    # вернётся в response — UI подхватит при перезагрузке.
    slug = ensure_unique_category_slug(slug)

    show_in_menu = request.form.get('show_in_menu', 'true').lower() == 'true'
    category = Category(
        name=name,
        slug=slug,
        description=description,
        parent_id=parent_id_norm,
        show_in_menu=show_in_menu
    )
    db.session.add(category)
    db.session.flush()  # Получаем ID до коммита

    if file:
        filename = secure_filename(file.filename)
        timestamp = datetime.now().strftime('%Y-%m-%d_%H-%M-%S')
        ext = os.path.splitext(filename)[1]
        final_filename = f"{timestamp}{ext}"
        folder = os.path.join(current_app.config['UPLOAD_FOLDER'], 'categories', str(category.id))
        os.makedirs(folder, exist_ok=True)
        file_path = os.path.join(folder, final_filename)
        file.save(file_path)
        category.image_url = f'/uploads/categories/{category.id}/{final_filename}'

    db.session.commit()

    return jsonify({
        'id': category.id,
        'name': category.name,
        'slug': category.slug,
        'description': category.description,
        'image_url': category.image_url,
        'parent_id': category.parent_id,
        'order': category.order,
        'show_in_menu': category.show_in_menu
    }), 201


@categories_bp.route('/<int:category_id>', methods=['PUT'])
def update_category(category_id):
    from utils.external_image import is_external_image_url, download_to_uploads, remove_local_upload

    category = Category.query.get_or_404(category_id)
    data = request.json

    # Если slug меняется и оказывается занят другой категорией — тихо
    # добавим суффикс. Юзер при следующем открытии увидит финальный slug.
    new_slug = data.get('slug')
    if new_slug and new_slug != category.slug:
        new_slug = ensure_unique_category_slug(new_slug, exclude_id=category_id)

    category.name = data['name']
    category.slug = new_slug or data['slug']
    category.description = data.get('description')

    # image_url обновляем только если он явно передан, чтобы случайно не
    # снести картинку при обновлении других полей.
    # Если приходит внешний http(s) URL — скачиваем в /uploads/categories/{id}/
    # и сохраняем локальный путь. Внешние ссылки никогда не сохраняем
    # «как есть», иначе картинка пропадёт когда стухнет источник.
    if 'image_url' in data:
        new_url = data.get('image_url')
        old_url = category.image_url
        if is_external_image_url(new_url):
            local_url, err = download_to_uploads(new_url, f'categories/{category_id}')
            if err:
                return jsonify({'error': f'Не удалось скачать картинку: {err}'}), 400
            if old_url and old_url.startswith('/uploads/') and old_url != local_url:
                remove_local_upload(old_url)
            category.image_url = local_url
        else:
            # null / пустая строка / уже локальный путь — пишем как есть.
            # При обнулении убираем старый файл с диска.
            if (new_url is None or new_url == '') and old_url and old_url.startswith('/uploads/'):
                remove_local_upload(old_url)
            category.image_url = new_url

    old_parent_id = category.parent_id
    category.parent_id = data.get('parent_id')

    from services.visibility import (
        descendant_ids, invalidate_category_cache, recompute_products_sql,
    )
    subtree = None
    if 'show_in_menu' in data:
        new_show_in_menu = bool(data['show_in_menu'])
        changed = new_show_in_menu != bool(category.show_in_menu)
        category.show_in_menu = new_show_in_menu
        # Выключатель рекурсивный в обе стороны: подкатегории следуют за
        # родителем, товары скрываются/возвращаются пересчётом видимости
        # (их собственные флаги не трогаем — включение вернёт как было).
        if changed:
            subtree = descendant_ids(category_id)
            Category.query.filter(Category.id.in_(subtree)).update(
                {Category.show_in_menu: new_show_in_menu}, synchronize_session=False)
    if 'is_new' in data:
        category.is_new = bool(data['is_new'])

    db.session.flush()
    invalidate_category_cache()
    if subtree is not None or old_parent_id != category.parent_id:
        # Сменился выключатель или родитель (могла попасть под скрытую ветку)
        recompute_products_sql(subtree or descendant_ids(category_id))
    db.session.commit()
    return jsonify(category.to_dict())


@categories_bp.route('/<int:category_id>', methods=['DELETE'])
def delete_category(category_id):
    try:
        from models.product import Product
        from models.homepage_categories import HomepageCategory
        
        category = Category.query.get_or_404(category_id)
        
        # Шаг 1: Собираем все ID категорий, которые будут удалены (включая дочерние)
        categories_to_delete = [category_id]
        
        def collect_children_recursive(parent_id):
            children = Category.query.filter_by(parent_id=parent_id).all()
            for child in children:
                categories_to_delete.append(child.id)
                collect_children_recursive(child.id)
        
        collect_children_recursive(category_id)
        
        # Шаг 1.5: адреса удаляемых категорий → 301 на родителя (или главную)
        from services.redirects import category_path, redirect_categories
        from services.visibility import current_staff_user_id
        deleted_slugs = [sl for (sl,) in db.session.query(Category.slug).filter(
            Category.id.in_(categories_to_delete)).all()]
        parent_cat = Category.query.get(category.parent_id) if category.parent_id else None
        redirect_categories(deleted_slugs, category_path(parent_cat.slug) if parent_cat else '/',
                            'category_delete', current_staff_user_id())

        # Шаг 2: Обрабатываем товары - устанавливаем category_id в NULL для всех товаров
        # в удаляемых категориях (включая родительскую и все дочерние)
        products_count = 0
        moved_product_ids = []
        if categories_to_delete:
            moved_product_ids = [pid for (pid,) in db.session.query(Product.id).filter(
                Product.category_id.in_(categories_to_delete)).all()]
            products_count = len(moved_product_ids)
            if products_count > 0:
                # Устанавливаем category_id в NULL для всех товаров
                Product.query.filter(Product.category_id.in_(categories_to_delete)).update(
                    {Product.category_id: None}, 
                    synchronize_session=False
                )
        
        # Шаг 3: Удаляем записи из homepage_categories
        if categories_to_delete:
            HomepageCategory.query.filter(HomepageCategory.category_id.in_(categories_to_delete)).delete(synchronize_session=False)
        
        # Шаг 4: Рекурсивно удаляем все дочерние категории (снизу вверх)
        # Сначала удаляем самые глубокие (листья), потом поднимаемся вверх к родителю
        
        def delete_children_recursive(parent_id):
            # Получаем прямых детей этой категории
            children = Category.query.filter_by(parent_id=parent_id).all()
            for child in children:
                # Сначала рекурсивно удаляем всех внуков и т.д. (уходим вглубь)
                delete_children_recursive(child.id)
                # После удаления всех потомков удаляем саму дочернюю категорию
                # Обновляем parent_id у любых оставшихся дочерних (на всякий случай)
                Category.query.filter(Category.parent_id == child.id).update(
                    {Category.parent_id: None},
                    synchronize_session=False
                )
                # Удаляем саму дочернюю категорию
                Category.query.filter(Category.id == child.id).delete(synchronize_session=False)
                db.session.flush()  # Применяем удаление сразу
        
        # Удаляем все дочерние категории рекурсивно
        delete_children_recursive(category_id)
        
        # Шаг 5: Удаляем саму родительскую категорию
        # Обновляем parent_id у любых оставшихся дочерних (на всякий случай)
        Category.query.filter(Category.parent_id == category_id).update(
            {Category.parent_id: None},
            synchronize_session=False
        )
        # Удаляем саму категорию
        Category.query.filter(Category.id == category_id).delete(synchronize_session=False)
        db.session.flush()

        # Товары остались без категории — пересчитать видимость (могли быть
        # скрыты только из-за выключенной категории).
        from services.visibility import invalidate_category_cache, recompute_products_by_ids
        invalidate_category_cache()
        recompute_products_by_ids(moved_product_ids)

        # Коммитим все изменения
        db.session.commit()
        
        message = 'Category deleted'
        if products_count > 0:
            message += f'. {products_count} product(s) were moved to uncategorized'
        
        return jsonify({'message': message}), 200
    except Exception as e:
        db.session.rollback()
        import traceback
        error_details = traceback.format_exc()
        current_app.logger.error(f"Error deleting category {category_id}: {error_details}")
        return jsonify({'error': f'Ошибка при удалении категории: {str(e)}', 'details': error_details}), 500


@categories_bp.route('/apply-sort', methods=['POST'])
def apply_sort():
    """
    Пересчитывает поле `order` у категорий согласно выбранному режиму
    сортировки. Body:
      { "mode": "alpha_asc" | "alpha_desc"
              | "products_desc" | "products_asc"
              | "children_desc"
              | "views_desc" | "views_asc",
        "include_children": bool,
        "period": "1m" | "6m" | "12m" | "all"  // только для views_*
      }

    include_children=false: сортируем только top-level (parent_id IS NULL).
    include_children=true:  сортируем детей КАЖДОГО родителя тем же
                            критерием, рекурсивно.

    После пересчёта — единая транзакция; возвращает {updated: N}.
    """
    from sqlalchemy import func as _f
    from models.product import Product
    from routes.customer_activity import category_views_counts

    data = request.get_json() or {}
    mode = data.get('mode')
    include_children = bool(data.get('include_children'))
    period = str(data.get('period') or '1m').strip().lower()

    valid_modes = {
        'alpha_asc', 'alpha_desc',
        'products_desc', 'products_asc',
        'children_desc',
        'views_desc', 'views_asc',
    }
    if mode not in valid_modes:
        return jsonify({'error': f'Unknown mode: {mode}'}), 400

    all_cats = Category.query.all()

    # Батчево: сколько товаров на каждую категорию (важно для products-*)
    if mode in ('products_desc', 'products_asc'):
        counts = dict(
            db.session.query(Product.category_id, _f.count(Product.id))
            .group_by(Product.category_id).all()
        )
    else:
        counts = {}

    # Батчево: сколько детей у каждой (важно для children_desc)
    if mode == 'children_desc':
        child_counts = {}
        for c in all_cats:
            if c.parent_id is not None:
                child_counts[c.parent_id] = child_counts.get(c.parent_id, 0) + 1
    else:
        child_counts = {}

    # Батчево: посещаемость из customer_activity за период (для views_*).
    # Берём ровно ту же функцию, которая обслуживает превью на клиенте,
    # чтобы «Применить к сайту» сохранил порядок, который админ видел.
    if mode in ('views_desc', 'views_asc'):
        views_counts = category_views_counts(period)
    else:
        views_counts = {}

    def sort_key(c):
        if mode == 'alpha_asc':
            return (c.name or '').lower()
        if mode == 'alpha_desc':
            # SQLAlchemy отдаёт сортировку по возрастанию — для убывания
            # переворачиваем через negate wrapper. Строки → инверт через
            # префикс, но проще держать флаг и сортировать вручную:
            return (c.name or '').lower()
        if mode == 'products_desc':
            return -(counts.get(c.id, 0))
        if mode == 'products_asc':
            return counts.get(c.id, 0)
        if mode == 'children_desc':
            return -(child_counts.get(c.id, 0))
        if mode == 'views_desc':
            return -(views_counts.get(c.id, 0))
        if mode == 'views_asc':
            return views_counts.get(c.id, 0)
        return 0

    # Группируем по parent_id (None = top-level)
    by_parent = {}
    for c in all_cats:
        by_parent.setdefault(c.parent_id, []).append(c)

    updated = 0

    def sort_group(parent_id):
        nonlocal updated
        group = by_parent.get(parent_id, [])
        group.sort(key=sort_key)
        if mode == 'alpha_desc':
            group.reverse()
        for idx, c in enumerate(group):
            if c.order != idx:
                c.order = idx
                updated += 1

    # Всегда сортируем top-level
    sort_group(None)

    if include_children:
        # Обходим всё дерево — сортируем каждую группу детей
        seen_parents = {None}
        stack = [c.id for c in by_parent.get(None, [])]
        while stack:
            pid = stack.pop()
            if pid in seen_parents:
                continue
            seen_parents.add(pid)
            sort_group(pid)
            for c in by_parent.get(pid, []):
                stack.append(c.id)

    db.session.commit()
    return jsonify({'success': True, 'updated': updated, 'mode': mode, 'include_children': include_children})


@categories_bp.route('/reorder', methods=['POST'])
def reorder_categories():
    data = request.get_json()

    if not isinstance(data, list):
        return jsonify({'error': 'Invalid data format'}), 400

    for item in data:
        category_id = item.get('id')
        order = item.get('order')

        if category_id is None or order is None:
            continue

        category = Category.query.get(category_id)
        if category:
            category.order = order

    db.session.commit()
    return jsonify({'message': 'Category order updated'}), 200
