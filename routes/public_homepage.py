from flask import Blueprint, jsonify, request
from flask_jwt_extended import verify_jwt_in_request, get_jwt
from sqlalchemy import func, case
from sqlalchemy.orm import joinedload
import math

from extensions import db
from models import ProductMedia
from models.banner import Banner
from models.category import Category
from models.benefit import Benefit
from models.brand import Brand
from models.homepage_block_title import HomepageBlockItem
from models.product import Product  # если есть
from models.homepage_block import HomepageBlock
from models.small_banner_card import SmallBanner
from models.header_settings import HeaderMenuItem, HeaderMenuItemProduct
from models.section_card import SectionCard
from models.product_availability_status import ProductAvailabilityStatus
from services.availability import availability_for, prefetch_delivery_rows
from utils.public_viewer import get_public_viewer_flags
from utils.brand_name import normalize_brand_name

public_homepage_bp = Blueprint('public_homepage', __name__)


def _is_system_user():
    """Check if current request has a valid JWT for admin/system user"""
    try:
        verify_jwt_in_request(optional=True)
        claims = get_jwt()
        return claims.get('role') in ('admin', 'system')
    except Exception:
        return False


# Публичный helper флагов видимости живёт в utils/public_viewer.py — одна
# точка проверки на весь бэк.
_public_product_visibility = get_public_viewer_flags


def _public_product_role_fields(p, can_see_supplier, can_see_wholesale, availability_statuses):
    """Поля товара, зависящие от роли viewer-а: supplier/wholesale_price/availability_status.

    availability_status считаем ВСЕГДА и кладём в payload готовым (dict), чтобы
    фронту не пришлось делать N+1 запросов на /check/{qty}?supplier_id=X;
    ровно это — причина, по которой supplier_id раньше утекал гостю.
    """
    status = availability_for(p, availability_statuses)
    out = {
        'supplier_id': p.supplier_id if can_see_supplier else None,
        'supplier_name': (p.supplier.name if p.supplier else None) if can_see_supplier else None,
        'wholesale_price': p.wholesale_price if can_see_wholesale else None,
        'availability_status': status,
    }
    if can_see_supplier:
        # Сотрудник видит скрытые товары — с флагом для бейджика «СКРЫТ»
        out['is_visible'] = bool(p.is_visible)
    return out


@public_homepage_bp.route('/public', methods=['GET'])
def get_public_info():
    return {"message": "Public API", "status": "ok"}


@public_homepage_bp.route('/public/sitemap-slugs', methods=['GET'])
def get_sitemap_slugs():
    """Список slug товаров и категорий для генерации sitemap на фронте."""
    show_hidden = _is_system_user()
    query = Product.query.filter_by(is_draft=False)
    if not show_hidden:
        query = query.filter_by(is_visible=True)
    product_slugs = [
        row[0] for row in
        query.with_entities(Product.slug).all()
    ]
    # Выключенные (сами или через предка) и пустые (нет видимых товаров во
    # всём поддереве, п.201) категории в sitemap не попадают
    from services.visibility import public_hidden_category_ids
    hidden_cats = public_hidden_category_ids()
    category_slugs = [
        slug for cid, slug in
        Category.query.with_entities(Category.id, Category.slug).all()
        if cid not in hidden_cats
    ]
    # Адреса, с которых стоит явный редирект (url_redirect), в sitemap не нужны
    from models.url_redirect import UrlRedirect
    # (редирект удалённой/слитой категории не считается, если её создали
    # заново — так же, как в services/redirects)
    redirected = {src for (src,) in db.session.query(UrlRedirect.source).filter(
        UrlRedirect.source.like('/product/%')
        | (UrlRedirect.source.like('/category/%')
           & UrlRedirect.reason.notin_(('category_delete', 'category_merge', 'new_tree')))).all()}
    if redirected:
        product_slugs = [s for s in product_slugs if f'/product/{s}/' not in redirected]
        category_slugs = [s for s in category_slugs if f'/category/{s}/' not in redirected]
    return jsonify({
        "products": product_slugs,
        "categories": category_slugs,
    })


@public_homepage_bp.route('/public/homepage', methods=['GET'])
def get_homepage_data():
    can_see_supplier, can_see_wholesale = _public_product_visibility()
    availability_statuses = ProductAvailabilityStatus.query.filter_by(active=True).order_by(ProductAvailabilityStatus.order).all()

    banners = Banner.query.filter_by(active=True).order_by(Banner.order).all()
    banners_data = [{
        'id': b.id,
        'title': b.title,
        'subtitle': b.subtitle,
        'image': b.image,
        'button_text': b.button_text,
        'button_link': b.button_link,
        'show_button': b.show_button,
        'open_in_new_tab': b.open_in_new_tab,
        'button_color': b.button_color,
        'button_text_color': b.button_text_color,
        'order': b.order
    } for b in banners]

    blocks = HomepageBlock.query.filter_by(active=True).order_by(HomepageBlock.order).all()

    # ✅ ОПТИМИЗАЦИЯ: Загружаем все элементы блоков одним запросом
    block_ids = [block.id for block in blocks]
    all_block_items = []
    if block_ids:
        all_block_items = HomepageBlockItem.query.filter(
            HomepageBlockItem.block_id.in_(block_ids)
        ).order_by(HomepageBlockItem.block_id, HomepageBlockItem.order).all()
    
    # Группируем элементы по block_id
    block_items_map = {}
    for item in all_block_items:
        if item.block_id not in block_items_map:
            block_items_map[item.block_id] = []
        block_items_map[item.block_id].append(item)

    # Собираем ID, которые понадобятся далее
    category_ids = set()
    brand_ids = set()
    benefit_ids = set()
    product_ids = set()
    small_banner_ids = set()
    section_card_ids = set()

    for block in blocks:
        block_items = block_items_map.get(block.id, [])

        for item in block_items:
            if not item.item_id:
                continue

            if block.type in ['category', 'categories']:
                category_ids.add(item.item_id)
            elif block.type in ['brand', 'brands']:
                brand_ids.add(item.item_id)
            elif block.type in ['benefit', 'benefits']:
                benefit_ids.add(item.item_id)
            elif block.type in ['product', 'products']:
                product_ids.add(item.item_id)
            elif block.type in ['small_banner', 'small_banners', 'info_cards']:
                small_banner_ids.add(item.item_id)
            elif block.type in ['section_card', 'section_cards']:
                section_card_ids.add(item.item_id)

    # Загружаем необходимые сущности одним запросом на каждый тип
    categories = {}
    if category_ids:
        categories = {
            c.id: c for c in Category.query.filter(Category.id.in_(category_ids)).all()
        }

    brands = {}
    if brand_ids:
        brands = {
            b.id: b for b in Brand.query.filter(Brand.id.in_(brand_ids)).all()
        }

    benefits = {}
    if benefit_ids:
        benefits = {
            b.id: b for b in Benefit.query.filter(Benefit.id.in_(benefit_ids)).all()
        }

    products = {}
    if product_ids:
        products = {
            p.id: p for p in Product.query.options(
                joinedload(Product.brand_info),
                joinedload(Product.status_info),
                joinedload(Product.category)
            ).filter(Product.id.in_(product_ids)).all()
        }

    if products:
        prefetch_delivery_rows(products.keys())

    # Загружаем первое изображение для каждого товара (если есть)
    product_first_images = {}
    if product_ids:
        media_items = ProductMedia.query \
            .filter(
                ProductMedia.product_id.in_(product_ids),
                ProductMedia.media_type == 'image'
            ) \
            .order_by(ProductMedia.product_id, ProductMedia.order) \
            .all()

        for media in media_items:
            if media.product_id not in product_first_images:
                product_first_images[media.product_id] = media

    small_banners_all = {}
    if small_banner_ids:
        small_banners_all = {
            b.id: b for b in SmallBanner.query.filter(SmallBanner.id.in_(small_banner_ids)).all()
        }

    section_cards_all = {}
    if section_card_ids:
        section_cards_all = {
            c.id: c for c in SectionCard.query.filter(
                SectionCard.id.in_(section_card_ids),
                SectionCard.active == True,
            ).all()
        }

    blocks_data = []
    # Гостям не показываем выключенные категории и скрытые товары в блоках
    # главной; сотрудникам — показываем с флагами для бейджика «СКРЫТ».
    from services.visibility import hidden_category_ids, empty_category_ids
    hidden_cats = hidden_category_ids()
    empty_cats = empty_category_ids()
    is_staff = can_see_supplier

    for block in blocks:
        block_items = block_items_map.get(block.id, [])
        items_data = []

        for item in block_items:
            if block.type in ['category', 'categories']:
                cat = categories.get(item.item_id)
                if cat and (is_staff or (cat.id not in hidden_cats and cat.id not in empty_cats)):
                    items_data.append({
                        'id': cat.id,
                        'name': cat.name,
                        'slug': cat.slug,
                        'image_url': cat.image_url,
                        'is_hidden': cat.id in hidden_cats,
                        'is_empty': cat.id in empty_cats,
                    })
            elif block.type in ['brand', 'brands']:
                br = brands.get(item.item_id)
                if br:
                    items_data.append({
                        'id': br.id,
                        'name': br.name,
                        'country': br.country,
                        'description': br.description,
                        'image_url': br.image_url
                    })
            elif block.type in ['benefit', 'benefits']:
                ben = benefits.get(item.item_id)
                if ben:
                    items_data.append({
                        'id': ben.id,
                        'icon': ben.icon,
                        'title': ben.title,
                        'description': ben.description
                    })
            elif block.type in ['product', 'products']:
                pr = products.get(item.item_id)
                if pr and (is_staff or (pr.is_visible and not pr.is_draft)):
                    first_image = product_first_images.get(pr.id)

                    status_data = None
                    if pr.status_info:
                        status_data = {
                            'id': pr.status_info.id,
                            'name': pr.status_info.name,
                            'background_color': pr.status_info.background_color,
                            'text_color': pr.status_info.text_color,
                        }

                    brand_data = None
                    if pr.brand_id and pr.brand_info:
                        # Используем relationship для получения информации о бренде
                        brand_data = {
                            'id': pr.brand_info.id,
                            'name': pr.brand_info.name,
                            'country': pr.brand_info.country,
                            'description': pr.brand_info.description,
                            'image_url': pr.brand_info.image_url
                        }

                    # Получаем информацию о категории
                    category_data = None
                    if pr.category:
                        category_data = {
                            'id': pr.category.id,
                            'name': pr.category.name,
                            'slug': pr.category.slug,
                            'image_url': pr.category.image_url,
                            'description': pr.category.description,
                            'parent_id': pr.category.parent_id
                        }

                    items_data.append({
                        'id': pr.id,
                        'name': pr.name,
                        'slug': pr.slug,
                        'price': pr.price,
                        'category_id': pr.category_id,
                        'category': category_data,
                        'status': status_data,
                        'brand_id': pr.brand_id,
                        'brand_info': brand_data,  # Используем brand_info вместо brand
                        'brand': brand_data,  # Для обратной совместимости
                        'quantity': pr.quantity,
                        'image_url': first_image.url if first_image else None,
                        **_public_product_role_fields(pr, can_see_supplier, can_see_wholesale, availability_statuses),
                    })
            elif block.type in ['section_card', 'section_cards']:
                sc = section_cards_all.get(item.item_id)
                if sc:
                    items_data.append({
                        'id': sc.id,
                        'name': sc.name,
                        'slug': sc.slug,
                        'description': sc.description or '',
                        'image_url': sc.image_url or '',
                        'banner_image_url': sc.banner_image_url or '',
                        'target': sc.target,
                        'link_url': sc.link_url or '',
                        'link_new_tab': bool(sc.link_new_tab),
                    })
            elif block.type in ['small_banner', 'small_banners', 'info_cards']:
                sb = small_banners_all.get(item.item_id)
                if sb:
                    items_data.append({
                        'id': sb.id,
                        'title': sb.title,
                        'description': sb.description,
                        'image_url': sb.image_url,
                        'background_image_url': sb.background_image_url,
                        'title_text_color': sb.title_text_color,
                        'description_text_color': sb.description_text_color,
                        'card_bg_color': sb.card_bg_color,
                        'show_button': sb.show_button,
                        'button_text': sb.button_text,
                        'button_text_color': sb.button_text_color,
                        'button_bg_color': sb.button_bg_color,
                        'button_link': sb.button_link,
                        'open_in_new_tab': sb.open_in_new_tab
                    })

        blocks_data.append({
            'id': block.id,
            'type': block.type,
            'title': block.title,
            'description': block.description,  # ✅ Добавлено поле описания
            'order': block.order,
            'carusel': block.carusel if block.type in ['category', 'categories', 'brand', 'brands', 'benefit', 'benefits', 'product', 'products',
                                                       'small_banner', 'small_banners', 'info_cards',
                                                       'section_card', 'section_cards'] else False,
            'show_title': block.show_title,
            'title_align': block.title_align,
            'background_color': block.background_color,
            'show_products_categories_filter': block.show_products_categories_filter,
            'brands_cards_per_row': block.brands_cards_per_row,
            'items': items_data
        })

    return jsonify({
        'banners': banners_data,
        'blocks': blocks_data
    })


@public_homepage_bp.route('/public/catalog/categories', methods=['GET'])
def get_catalog_categories():
    """Получить категории для каталожных панелей (с иерархией, изображениями и количеством товаров)"""
    show_hidden = _is_system_user()
    # Получаем категории: для системных пользователей — все, для остальных — только show_in_menu=True
    try:
        cat_query = Category.query
        if not show_hidden:
            cat_query = cat_query.filter_by(show_in_menu=True)
        all_categories = cat_query.order_by(Category.parent_id, Category.order).all()
    except Exception:
        all_categories = Category.query.order_by(Category.parent_id, Category.order).all()

    category_ids = [c.id for c in all_categories]
    product_counts = {}

    if category_ids:
        counts_q = (
            db.session.query(Product.category_id, func.count(Product.id))
            .filter(Product.category_id.in_(category_ids))
        )
        if not show_hidden:
            counts_q = counts_q.filter(Product.is_visible.is_(True))
        counts_query = counts_q.group_by(Product.category_id).all()
        product_counts = {category_id: count for category_id, count in counts_query}

    # Сотрудникам отдаём и выключенные — с флагом is_hidden (бейджик «СКРЫТ»),
    # и пустые — с флагом is_empty. Гостю пустые (нет видимых товаров во
    # всём поддереве, п.201) в меню не показываем.
    from services.visibility import hidden_category_ids, empty_category_ids
    hidden_cats = hidden_category_ids()
    empty_cats = empty_category_ids()
    if not show_hidden:
        all_categories = [c for c in all_categories if c.id not in empty_cats]

    # Создаем словарь для быстрого доступа
    categories_dict = {c.id: {
        'id': c.id,
        'name': c.name,
        'slug': c.slug,
        'image_url': c.image_url,
        'description': c.description,
        'parent_id': c.parent_id,
        'order': c.order,
        'is_hidden': c.id in hidden_cats,
        'is_empty': c.id in empty_cats,
                        'children': [],
                        'product_count': product_counts.get(c.id, 0)
    } for c in all_categories}
    
    # Строим иерархию
    root_categories = []
    for cat in all_categories:
        cat_data = categories_dict[cat.id]
        if cat.parent_id is None:
            # Корневая категория
            root_categories.append(cat_data)
        else:
            # Вложенная категория
            parent = categories_dict.get(cat.parent_id)
            if parent:
                parent['children'].append(cat_data)
    
    # Сортируем корневые категории по order
    root_categories.sort(key=lambda x: x['order'] or 0)
    
    # Рекурсивно сортируем дочерние категории
    def sort_children(categories):
        for cat in categories:
            if cat['children']:
                cat['children'].sort(key=lambda x: x['order'] or 0)
                sort_children(cat['children'])
    
    sort_children(root_categories)

    def apply_product_counts(category):
        direct_count = product_counts.get(category['id'], 0)
        children_total = 0
        for child in category['children']:
            children_total += apply_product_counts(child)
        total_count = direct_count + children_total
        category['direct_product_count'] = direct_count
        category['product_count'] = total_count
        return total_count

    for root in root_categories:
        apply_product_counts(root)
    
    return jsonify(root_categories)


def _collect_descendant_category_ids(root_ids: list[int]) -> list[int]:
    """
    Собрать все id категорий-потомков (включая сами root_ids) BFS.
    Без рекурсивных SQL — простой обход по parent_id за N пачек.
    """
    if not root_ids:
        return []
    seen: set[int] = set(root_ids)
    frontier: list[int] = list(root_ids)
    while frontier:
        rows = (
            db.session.query(Category.id)
            .filter(Category.parent_id.in_(frontier))
            .all()
        )
        next_frontier = []
        for (cid,) in rows:
            if cid not in seen:
                seen.add(cid)
                next_frontier.append(cid)
        frontier = next_frontier
    return list(seen)


@public_homepage_bp.route('/public/section-cards', methods=['GET'])
def get_public_section_cards():
    """
    Публичный список всех активных карточек разделов («сфер применения»),
    отсортированных по order. Используется страницей /sections на витрине —
    аналог /brands для брендов.
    """
    cards = (
        SectionCard.query
        .filter_by(active=True)
        .order_by(SectionCard.order, SectionCard.id)
        .all()
    )
    return jsonify([c.to_dict(include_categories=False) for c in cards])


@public_homepage_bp.route('/public/section/<string:slug>', methods=['GET'])
def get_section_card_page(slug: str):
    """
    Страница-агрегатор для SectionCard с target='categories'. Отдаёт саму
    карточку + список товаров из привязанных категорий (и всех их
    подкатегорий) с пагинацией/фильтром брендов/сортировкой — как обычная
    страница категории.
    """
    show_hidden = _is_system_user()
    can_see_supplier, can_see_wholesale = _public_product_visibility()
    availability_statuses = ProductAvailabilityStatus.query.filter_by(active=True).order_by(ProductAvailabilityStatus.order).all()
    card = SectionCard.query.filter_by(slug=slug, active=True).first()
    if card is None:
        from flask import abort
        abort(404)

    root_category_ids = [c.category_id for c in card.categories]
    all_category_ids = _collect_descendant_category_ids(root_category_ids)

    page = request.args.get('page', default=1, type=int) or 1
    per_page = request.args.get('per_page', default=20, type=int) or 20
    per_page = max(1, min(per_page, 100))
    search_query = request.args.get('search', default='', type=str).strip()
    brand_filter = request.args.get('brand', default=None, type=str)
    sort_by = request.args.get('sort', default='name', type=str)
    # Опциональный фильтр «показать только эту категорию (и её подкатегории)»
    # — из клика по чипу-категории на странице. Валидируем: id должен быть
    # среди ЛЮБЫХ потомков корневых привязок раздела (включая сами корни),
    # чтобы позволить сужение до подкатегории. Всё что вне scope раздела —
    # игнорируем, никакого произвольного просмотра снаружи.
    all_ids_set = set(all_category_ids)
    filter_cat_id = request.args.get('category_id', default=None, type=int)
    if filter_cat_id is not None and filter_cat_id in all_ids_set:
        active_category_ids = _collect_descendant_category_ids([filter_cat_id])
    else:
        filter_cat_id = None
        active_category_ids = all_category_ids

    query = Product.query.options(
        joinedload(Product.brand_info),
        joinedload(Product.status_info),
        joinedload(Product.category),
    )
    if active_category_ids:
        query = query.filter(Product.category_id.in_(active_category_ids))
    else:
        # У карточки нет привязок → пустая страница (не 404, чтобы hero
        # с баннером и описанием всё равно показался).
        query = query.filter(Product.id.is_(None))
    if not show_hidden:
        query = query.filter(Product.is_visible == True)

    if search_query:
        query = query.filter(Product.name.ilike(f'%{search_query}%'))
    if brand_filter and brand_filter != 'all':
        # Нормализуем входящее имя бренда (?brand=KAYMAN → Kayman) и
        # ищем case-insensitive, чтобы фильтр работал независимо от регистра.
        _brand_norm = normalize_brand_name(brand_filter)
        brand_obj = Brand.query.filter(func.lower(Brand.name) == _brand_norm.lower()).first()
        if brand_obj:
            query = query.filter(Product.brand_id == brand_obj.id)

    if sort_by == 'price_asc':
        query = query.order_by(Product.price.asc())
    elif sort_by == 'price_desc':
        query = query.order_by(Product.price.desc())
    else:
        query = query.order_by(Product.name.asc())

    total_count = query.count()
    total_pages = math.ceil(total_count / per_page) if total_count else 0
    if total_pages and page > total_pages:
        page = total_pages
    if page < 1:
        page = 1

    products = query.offset((page - 1) * per_page).limit(per_page).all()

    product_ids = [p.id for p in products]
    prefetch_delivery_rows(product_ids)
    media_items = []
    if product_ids:
        media_items = (
            ProductMedia.query
            .filter(
                ProductMedia.product_id.in_(product_ids),
                ProductMedia.media_type == 'image',
            )
            .order_by(ProductMedia.product_id, ProductMedia.order)
            .all()
        )
    product_images = {}
    for media in media_items:
        if media.product_id not in product_images:
            product_images[media.product_id] = media

    # Все бренды раздела (для фильтра) — со всех категорий/подкатегорий
    all_brands = {}
    if all_category_ids:
        brands_query = Product.query.filter(Product.category_id.in_(all_category_ids))
        if not show_hidden:
            brands_query = brands_query.filter(Product.is_visible == True)
        brand_ids = [
            row[0] for row in
            brands_query.with_entities(Product.brand_id).distinct().all()
            if row[0]
        ]
        if brand_ids:
            for b in Brand.query.filter(Brand.id.in_(brand_ids)).all():
                all_brands[b.id] = {
                    'id': b.id,
                    'name': b.name,
                    'country': b.country,
                    'description': b.description,
                    'image_url': b.image_url,
                }

    products_data = []
    for p in products:
        first_image = product_images.get(p.id)
        status_data = None
        if p.status_info:
            status_data = {
                'id': p.status_info.id,
                'name': p.status_info.name,
                'background_color': p.status_info.background_color,
                'text_color': p.status_info.text_color,
            }
        brand_data = None
        if p.brand_id and p.brand_info:
            brand_data = {
                'id': p.brand_info.id,
                'name': p.brand_info.name,
                'country': p.brand_info.country,
                'description': p.brand_info.description,
                'image_url': p.brand_info.image_url,
            }
        products_data.append({
            'id': p.id,
            'name': p.name,
            'slug': p.slug,
            'price': p.price,
            'status': status_data,
            'brand_id': p.brand_id,
            'brand_info': brand_data,
            'brand': brand_data,
            'quantity': p.quantity,
            'image_url': first_image.url if first_image else None,
            'category_id': p.category_id,
            'category': {
                'id': p.category.id,
                'name': p.category.name,
                'slug': p.category.slug,
            } if p.category else None,
            **_public_product_role_fields(p, can_see_supplier, can_see_wholesale, availability_statuses),
        })

    # Корневые (напрямую привязанные) категории — вернём как дети раздела,
    # чтобы фронт мог показать «Смотрите также» внутри /section/<slug>.
    children_data = []
    if root_category_ids:
        root_cats = Category.query.filter(Category.id.in_(root_category_ids)).all()
        if not show_hidden:
            from services.visibility import public_hidden_category_ids
            _hidden = public_hidden_category_ids()
            root_cats = [c for c in root_cats if c.id not in _hidden]
        # Сохраним порядок из привязок карточки
        order_map = {cid: i for i, cid in enumerate(root_category_ids)}
        root_cats.sort(key=lambda c: order_map.get(c.id, 0))
        children_data = [{
            'id': c.id,
            'name': c.name,
            'slug': c.slug,
            'image_url': c.image_url,
            'description': c.description,
            'parent_id': c.parent_id,
        } for c in root_cats]

    return jsonify({
        'section_card': {
            'id': card.id,
            'name': card.name,
            'slug': card.slug,
            'description': card.description or '',
            'image_url': card.image_url or '',
            'banner_image_url': card.banner_image_url or '',
            'presentation_pdf_url': card.presentation_pdf_url or '',
        },
        'children': children_data,
        'products': products_data,
        'brands': list(all_brands.values()),
        'pagination': {
            'page': page,
            'per_page': per_page,
            'total_count': total_count,
            'total_pages': total_pages,
        },
    })


def _render_custom_section_response(custom: HeaderMenuItem, show_hidden: bool):
    """
    Отдаёт кастомный раздел шапки в формате обычной категории. Товары —
    только те, что курировал админ (через HeaderMenuItemProduct), с
    учётом их order и is_visible.
    """
    can_see_supplier, can_see_wholesale = _public_product_visibility()
    availability_statuses = ProductAvailabilityStatus.query.filter_by(active=True).order_by(ProductAvailabilityStatus.order).all()
    page = request.args.get('page', default=1, type=int) or 1
    per_page = request.args.get('per_page', default=20, type=int) or 20
    per_page = max(1, min(per_page, 100))
    search_query = request.args.get('search', default='', type=str).strip()
    brand_filter = request.args.get('brand', default=None, type=str)
    sort_by = request.args.get('sort', default='name', type=str)

    query = (
        db.session.query(Product, HeaderMenuItemProduct.order)
        .options(
            joinedload(Product.brand_info),
            joinedload(Product.status_info),
            joinedload(Product.category),
        )
        .join(HeaderMenuItemProduct, HeaderMenuItemProduct.product_id == Product.id)
        .filter(HeaderMenuItemProduct.menu_item_id == custom.id)
    )
    if not show_hidden:
        query = query.filter(Product.is_visible == True)

    if search_query:
        query = query.filter(Product.name.ilike(f'%{search_query}%'))
    if brand_filter and brand_filter != 'all':
        # Нормализуем входящее имя бренда (?brand=KAYMAN → Kayman) и
        # ищем case-insensitive, чтобы фильтр работал независимо от регистра.
        _brand_norm = normalize_brand_name(brand_filter)
        brand_obj = Brand.query.filter(func.lower(Brand.name) == _brand_norm.lower()).first()
        if brand_obj:
            query = query.filter(Product.brand_id == brand_obj.id)

    if sort_by == 'price_asc':
        query = query.order_by(Product.price.asc())
    elif sort_by == 'price_desc':
        query = query.order_by(Product.price.desc())
    elif sort_by == 'name':
        query = query.order_by(Product.name.asc())
    else:
        # По умолчанию — тот порядок, что задал админ в разделе
        query = query.order_by(HeaderMenuItemProduct.order, HeaderMenuItemProduct.id)

    total_count = query.count()
    total_pages = math.ceil(total_count / per_page) if total_count else 0
    if total_pages and page > total_pages:
        page = total_pages
    if page < 1:
        page = 1

    rows = query.offset((page - 1) * per_page).limit(per_page).all()
    products = [r[0] for r in rows]

    product_ids = [p.id for p in products]
    prefetch_delivery_rows(product_ids)
    media_items = []
    if product_ids:
        media_items = (
            ProductMedia.query
            .filter(
                ProductMedia.product_id.in_(product_ids),
                ProductMedia.media_type == 'image',
            )
            .order_by(ProductMedia.product_id, ProductMedia.order)
            .all()
        )
    product_images: dict = {}
    for media in media_items:
        if media.product_id not in product_images:
            product_images[media.product_id] = media

    # Все бренды раздела (не только со страницы) — для фильтра слева
    all_brands_query = (
        db.session.query(Product.brand_id)
        .join(HeaderMenuItemProduct, HeaderMenuItemProduct.product_id == Product.id)
        .filter(HeaderMenuItemProduct.menu_item_id == custom.id)
    )
    if not show_hidden:
        all_brands_query = all_brands_query.filter(Product.is_visible == True)
    brand_ids = [row[0] for row in all_brands_query.distinct().all() if row[0]]
    all_brands: dict = {}
    if brand_ids:
        for b in Brand.query.filter(Brand.id.in_(brand_ids)).all():
            all_brands[b.id] = {
                'id': b.id,
                'name': b.name,
                'country': b.country,
                'description': b.description,
                'image_url': b.image_url,
            }

    products_data = []
    for p in products:
        first_image = product_images.get(p.id)
        status_data = None
        if p.status_info:
            status_data = {
                'id': p.status_info.id,
                'name': p.status_info.name,
                'background_color': p.status_info.background_color,
                'text_color': p.status_info.text_color,
            }
        brand_data = None
        if p.brand_id and p.brand_info:
            brand_data = {
                'id': p.brand_info.id,
                'name': p.brand_info.name,
                'country': p.brand_info.country,
                'description': p.brand_info.description,
                'image_url': p.brand_info.image_url,
            }
        products_data.append({
            'id': p.id,
            'name': p.name,
            'slug': p.slug,
            'price': p.price,
            'status': status_data,
            'brand_id': p.brand_id,
            'brand_info': brand_data,
            'brand': brand_data,
            'quantity': p.quantity,
            'image_url': first_image.url if first_image else None,
            # Категория товара — для compare-context (сравнение только
            # внутри одной категории). В кастомном разделе товары могут
            # быть из разных категорий — отдаём оригинальный category_id
            # каждого товара, чтобы cross-category защита работала.
            'category_id': p.category_id,
            **_public_product_role_fields(p, can_see_supplier, can_see_wholesale, availability_statuses),
        })

    return jsonify({
        # Отдаём в поле 'category' — фронт этот роут читает как категорию
        'category': {
            'id': None,
            'name': custom.custom_name or '',
            'slug': custom.custom_slug,
            'image_url': None,
            'description': None,
            'parent_id': None,
            'is_custom_section': True,  # маркер для фронта — при желании показать чип «раздел»
        },
        'children': [],
        'products': products_data,
        'brands': list(all_brands.values()),
        'pagination': {
            'page': page,
            'per_page': per_page,
            'total_count': total_count,
            'total_pages': total_pages,
        },
    })


@public_homepage_bp.route('/public/category/<string:slug>', methods=['GET'])
def get_category_with_children_and_products(slug):
    show_hidden = _is_system_user()
    can_see_supplier, can_see_wholesale = _public_product_visibility()
    availability_statuses = ProductAvailabilityStatus.query.filter_by(active=True).order_by(ProductAvailabilityStatus.order).all()
    category = Category.query.filter_by(slug=slug).first()
    # Fallback: если категории с таким slug нет — ищем custom-раздел
    # шапки (admin → Шапка → Разделы категорий → «Свой раздел»). Для
    # фронта возвращаем ту же структуру, что и для обычной категории.
    if category is None:
        custom = HeaderMenuItem.query.filter_by(
            kind='custom', custom_slug=slug, is_active=True
        ).first()
        if custom is None:
            from flask import abort
            abort(404)
        return _render_custom_section_response(custom, show_hidden)

    # Выключенная категория (сама или через предка): гостю — 404,
    # сотруднику — отдаём с is_hidden (бейджик «СКРЫТ»).
    from services.visibility import hidden_category_ids, empty_category_ids
    hidden_cats = hidden_category_ids()
    empty_cats = empty_category_ids()
    category_hidden = category.id in hidden_cats
    if category_hidden and not show_hidden:
        from flask import abort
        abort(404)

    # 🔹 Вложенные подкатегории
    child_categories = Category.query.filter_by(parent_id=category.id).all()
    children_data = [{
        'id': c.id,
        'name': c.name,
        'slug': c.slug,
        'image_url': c.image_url,
        'description': c.description,
        'parent_id': c.parent_id,
        'is_hidden': c.id in hidden_cats,
        'is_empty': c.id in empty_cats,
    } for c in child_categories
        if show_hidden or (c.id not in hidden_cats and c.id not in empty_cats)]
    # Число товаров в каждой подкатегории вместе с её вложенными — для плиток
    if children_data:
        from services.visibility import descendant_ids
        sub_ids = {ch['id']: descendant_ids(ch['id']) for ch in children_data}
        all_ids = [i for ids in sub_ids.values() for i in ids]
        cnt_q = db.session.query(Product.category_id, func.count(Product.id))             .filter(Product.category_id.in_(all_ids))
        if not show_hidden:
            cnt_q = cnt_q.filter(Product.is_visible == True)
        per_cat = dict(cnt_q.group_by(Product.category_id).all())
        for ch in children_data:
            ch['product_count'] = sum(per_cat.get(i, 0) for i in sub_ids[ch['id']])
        # порядок — как в дереве (order), а не как вернула база
        order = {c.id: (c.order or 0, c.name) for c in child_categories}
        children_data.sort(key=lambda ch: order.get(ch['id'], (0, '')))

    # ✅ ПАГИНАЦИЯ: Получаем параметры пагинации и фильтрации
    page = request.args.get('page', default=1, type=int) or 1
    per_page = request.args.get('per_page', default=20, type=int) or 20
    per_page = max(1, min(per_page, 100))  # Ограничиваем до 100 товаров на страницу
    
    # Фильтры
    search_query = request.args.get('search', default='', type=str).strip()
    brand_filter = request.args.get('brand', default=None, type=str)
    sort_by = request.args.get('sort', default='name', type=str)

    # Базовый набор: товары категории (+ видимость и строка поиска) —
    # от него считаются и список, и счётчики фильтров.
    base_query = Product.query.filter(Product.category_id == category.id)
    if not show_hidden:
        base_query = base_query.filter(Product.is_visible == True)
    # Категория с подкатегориями показывает свои товары вместе с товарами
    # всех вложенных (решение юзера 2026-12-07: иначе «Холодильное» с 4
    # своими товарами выглядело почти пустым); фильтры считаются по ним же.
    includes_subcategories = False
    if child_categories:
        from services.visibility import descendant_ids
        base_query = Product.query.filter(Product.category_id.in_(descendant_ids(category.id)))
        if not show_hidden:
            base_query = base_query.filter(Product.is_visible == True)
        includes_subcategories = True
    if search_query:
        base_query = base_query.filter(Product.name.ilike(f'%{search_query}%'))

    # Фильтры (п.210–211): цена, бренды, наличие, характеристики —
    # services/category_filters.py. Старый ?brand=<имя> (мобильная
    # страница) превращается в brand_ids.
    from services.category_filters import parse_filters, apply_filters, build_facets
    filters = parse_filters(request.args)
    if brand_filter and brand_filter != 'all' and not filters['brand_ids']:
        _brand_norm = normalize_brand_name(brand_filter)
        brand_obj = Brand.query.filter(func.lower(Brand.name) == _brand_norm.lower()).first()
        if brand_obj:
            filters['brand_ids'] = [brand_obj.id]
    with_facets = request.args.get('with_facets', '').strip() in ('1', 'true', 'yes')

    query = apply_filters(base_query, filters).options(
        joinedload(Product.brand_info),
        joinedload(Product.status_info),
        joinedload(Product.category)
    )
    
    # Применяем сортировку
    if sort_by == 'name':
        query = query.order_by(Product.name.asc())
    elif sort_by == 'price_asc':
        # Цена 0 = «по запросу» — в конец при сортировке по цене
        query = query.order_by(case((func.coalesce(Product.price, 0) <= 0, 1), else_=0), Product.price.asc())
    elif sort_by == 'price_desc':
        query = query.order_by(case((func.coalesce(Product.price, 0) <= 0, 1), else_=0), Product.price.desc())
    else:
        query = query.order_by(Product.name.asc())
    
    # Получаем общее количество товаров (до пагинации)
    total_count = query.count()
    total_pages = math.ceil(total_count / per_page) if total_count else 0
    
    # Корректируем номер страницы
    if total_pages and page > total_pages:
        page = total_pages
    if page < 1:
        page = 1
    
    # ✅ ПАГИНАЦИЯ: Применяем пагинацию
    products = query.offset((page - 1) * per_page).limit(per_page).all()
    
    # ✅ ОПТИМИЗАЦИЯ: Загружаем изображения одним запросом только для товаров на странице
    product_ids = [p.id for p in products]
    prefetch_delivery_rows(product_ids)
    media_items = []
    if product_ids:
        media_items = ProductMedia.query \
            .filter(
                ProductMedia.product_id.in_(product_ids),
                ProductMedia.media_type == 'image'
            ) \
            .order_by(ProductMedia.product_id, ProductMedia.order) \
            .all()
    
    # Создаем словарь {product_id: first_image}
    product_images = {}
    for media in media_items:
        if media.product_id not in product_images:
            product_images[media.product_id] = media
    
    # ✅ ОПТИМИЗАЦИЯ: Для получения всех уникальных брендов категории делаем отдельный запрос
    # (не только из товаров на текущей странице, а из всех товаров категории)
    brands_query = base_query
    all_category_products = brands_query.with_entities(Product.brand_id).distinct().all()
    
    brand_ids = [p.brand_id for p in all_category_products if p.brand_id]
    all_brands = {}
    if brand_ids:
        brands_list = Brand.query.filter(Brand.id.in_(brand_ids)).all()
        all_brands = {b.id: {
            'id': b.id,
            'name': b.name,
            'country': b.country,
            'description': b.description,
            'image_url': b.image_url
        } for b in brands_list}
    
    # ✅ ОПТИМИЗАЦИЯ: Собираем данные товаров на странице
    unique_brands = {}
    products_data = []
    
    for p in products:
        first_image = product_images.get(p.id)

        status_data = None
        if p.status_info:
            status_data = {
                'id': p.status_info.id,
                'name': p.status_info.name,
                'background_color': p.status_info.background_color,
                'text_color': p.status_info.text_color,
            }

        # 🔹 Получить объект бренда через relationship
        brand_data = None
        if p.brand_id and p.brand_info:
            brand_data = {
                'id': p.brand_info.id,
                'name': p.brand_info.name,
                'country': p.brand_info.country,
                'description': p.brand_info.description,
                'image_url': p.brand_info.image_url
            }
            # Сохраняем бренд в словарь (избегаем дубликатов и дополнительных запросов)
            unique_brands[p.brand_info.id] = brand_data

        products_data.append({
            'id': p.id,
            'name': p.name,
            'slug': p.slug,
            'price': p.price,
            'status': status_data,
            'brand_id': p.brand_id,
            'brand_info': brand_data,  # Используем brand_info вместо brand
            'brand': brand_data,  # Для обратной совместимости
            'quantity': p.quantity,
            'image_url': first_image.url if first_image else None,
            # Категория товара — для сравнения (compare-context на фронте
            # проверяет одну ли категорию у выбранных). Без этих полей
            # cross-category защита давала false-positive.
            # В ленте раздела (товары подкатегорий) — собственная категория товара.
            'category_id': p.category_id if includes_subcategories else category.id,
            'category': {
                'id': p.category.id,
                'name': p.category.name,
                'slug': p.category.slug,
            } if includes_subcategories and p.category else {
                'id': category.id,
                'name': category.name,
                'slug': category.slug,
            },
            **_public_product_role_fields(p, can_see_supplier, can_see_wholesale, availability_statuses),
        })

    # ✅ ОПТИМИЗАЦИЯ: Возвращаем все уникальные бренды категории (не только со страницы)
    brands_data = list(all_brands.values())

    return jsonify({
        'category': {
            'id': category.id,
            'name': category.name,
            'slug': category.slug,
            'image_url': category.image_url,
            'description': category.description,
            'parent_id': category.parent_id,
            'is_hidden': category_hidden,
            # Пустая (п.201): страница открывается, но фронт ставит noindex
            'is_empty': category.id in empty_cats,
            # Своих товаров нет — в списке товары всех подкатегорий
            'includes_subcategories': includes_subcategories,
        },
        'children': children_data,
        'products': products_data,
        'brands': brands_data,
        **({'facets': build_facets(base_query, filters)} if with_facets else {}),
        'pagination': {
            'page': page,
            'per_page': per_page,
            'total_count': total_count,
            'total_pages': total_pages
        }
    })
