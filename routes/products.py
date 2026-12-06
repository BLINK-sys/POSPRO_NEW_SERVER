import os
import shutil
import re
import unicodedata
import math
from flask import Blueprint, request, jsonify, current_app
from flask_jwt_extended import verify_jwt_in_request, get_jwt
import logging
from sqlalchemy.orm import joinedload
from sqlalchemy import func, case
from utils.brand_name import normalize_brand_name
from services.availability import availability_for, prefetch_delivery_rows
from extensions import db
from models import ProductDocument, ProductCharacteristic
from models.product import Product
from models.media import ProductMedia
from models.brand import Brand
from models.category import Category
from models.supplier import Supplier
from models.product_availability_status import ProductAvailabilityStatus
from models.favorite import Favorite
from models.cart import Cart
from models.order import OrderItem
from models.product_warehouse_cost import ProductWarehouseCost
from models.warehouse import Warehouse

products_bp = Blueprint('products', __name__)
logger = logging.getLogger(__name__)


def _is_system_user():
    """Check if current request has a valid JWT for admin/system user"""
    try:
        verify_jwt_in_request(optional=True)
        claims = get_jwt()
        role = claims.get('role')
        is_system = role in ('admin', 'system')
        if is_system:
            logger.info(f"[_is_system_user] role={role}, showing hidden items")
        return is_system
    except Exception as e:
        logger.debug(f"[_is_system_user] no JWT: {e}")
        return False


def get_availability_status_for_quantity(quantity: int, statuses_cache=None, supplier_id=None, warehouse_id=None):
    """Статус наличия без контекста товара (склад → поставщик → общий).
    Для товаров используйте services.availability.availability_for — там ещё
    выбор самого быстрого склада и срок поставки. Возвращает ПУБЛИЧНЫЙ dict
    (без supplier_id/supplier_name статуса — SEO-утечка)."""
    from services.availability import pick_status
    statuses = statuses_cache
    if statuses is None:
        statuses = ProductAvailabilityStatus.query.filter_by(active=True).order_by(ProductAvailabilityStatus.order).all()
    s = pick_status(statuses, quantity, supplier_id, warehouse_id)
    return s.to_public_dict() if s is not None else None

def safe_slugify(text):
    """
    Безопасная функция для создания slug из текста.
    Работает с Python 3 и поддерживает русские символы.
    """
    if not text:
        return ''
    
    # Нормализуем Unicode символы
    text = unicodedata.normalize('NFKD', str(text))
    
    # Заменяем русские символы на латинские аналоги
    russian_to_latin = {
        'а': 'a', 'б': 'b', 'в': 'v', 'г': 'g', 'д': 'd', 'е': 'e', 'ё': 'e',
        'ж': 'zh', 'з': 'z', 'и': 'i', 'й': 'y', 'к': 'k', 'л': 'l', 'м': 'm',
        'н': 'n', 'о': 'o', 'п': 'p', 'р': 'r', 'с': 's', 'т': 't', 'у': 'u',
        'ф': 'f', 'х': 'h', 'ц': 'ts', 'ч': 'ch', 'ш': 'sh', 'щ': 'sch',
        'ъ': '', 'ы': 'y', 'ь': '', 'э': 'e', 'ю': 'yu', 'я': 'ya',
        'А': 'A', 'Б': 'B', 'В': 'V', 'Г': 'G', 'Д': 'D', 'Е': 'E', 'Ё': 'E',
        'Ж': 'Zh', 'З': 'Z', 'И': 'I', 'Й': 'Y', 'К': 'K', 'Л': 'L', 'М': 'M',
        'Н': 'N', 'О': 'O', 'П': 'P', 'Р': 'R', 'С': 'S', 'Т': 'T', 'У': 'U',
        'Ф': 'F', 'Х': 'H', 'Ц': 'Ts', 'Ч': 'Ch', 'Ш': 'Sh', 'Щ': 'Sch',
        'Ъ': '', 'Ы': 'Y', 'Ь': '', 'Э': 'E', 'Ю': 'Yu', 'Я': 'Ya'
    }
    
    # Заменяем русские символы
    for russian, latin in russian_to_latin.items():
        text = text.replace(russian, latin)
    
    # Удаляем все символы кроме букв, цифр и пробелов
    text = re.sub(r'[^\w\s-]', '', text)
    
    # Заменяем пробелы на дефисы
    text = re.sub(r'[-\s]+', '-', text)
    
    # Удаляем начальные и конечные дефисы
    text = text.strip('-')
    
    # Приводим к нижнему регистру
    return text.lower()

def generate_unique_slug(name, product_id=None):
    base_slug = safe_slugify(name)
    slug = base_slug
    counter = 1

    while True:
        query = Product.query.filter_by(slug=slug)
        if product_id:
            query = query.filter(Product.id != product_id)
        if not query.first():
            break
        slug = f"{base_slug}-{counter}"
        counter += 1

    return slug


# 🔹 Создать черновик
@products_bp.route('/draft', methods=['POST'])
def create_draft_product():
    try:
        import uuid
        import time
        from datetime import datetime, timedelta

        # Auto-cleanup: delete drafts older than 24 hours
        try:
            cutoff = datetime.now() - timedelta(hours=4)
            old_drafts = Product.query.filter(
                Product.is_draft == True,
                Product.slug.like('draft-%')
            ).all()
            for draft in old_drafts:
                # Check by article timestamp
                try:
                    parts = draft.article.split('-')
                    if len(parts) >= 2:
                        ts = int(parts[1])
                        if ts < int(cutoff.timestamp()):
                            db.session.delete(draft)
                except (ValueError, IndexError):
                    # Can't parse timestamp, delete if name is empty
                    if not draft.name:
                        db.session.delete(draft)
            db.session.commit()
        except Exception:
            db.session.rollback()

        # Generate unique article and slug for draft
        ts = int(time.time())
        uid = str(uuid.uuid4())[:8]
        unique_article = f"DRAFT-{ts}-{uid}"
        unique_slug = f"draft-{ts}-{uid}"

        draft_product = Product(
            name='',
            article=unique_article,
            slug=unique_slug,
            price=0,
            wholesale_price=0,
            quantity=0,
            is_visible=False,
            auto_visible=False,
            country='',
            brand_id=None,
            description='',
            status=None,
            is_draft=True,
            category_id=None
        )

        db.session.add(draft_product)
        db.session.commit()

        return jsonify({"id": draft_product.id, "article": draft_product.article, "success": True}), 201

    except Exception as e:
        db.session.rollback()
        return jsonify({"message": str(e), "success": False}), 500


# 🔹 Удалить черновик + папку
@products_bp.route('/draft/<int:product_id>', methods=['DELETE'])
def delete_draft(product_id):
    try:
        print(f"Начало удаления черновика ID: {product_id}")
        
        product = Product.query.get_or_404(product_id)
        print(f"Товар найден: {product.name} (ID: {product.id}, is_draft: {product.is_draft})")
        
        if not product.is_draft:
            print(f"Попытка удалить не-черновик товар ID: {product_id}")
            return jsonify({'error': 'Cannot delete finalized product'}), 400

        # Удаляем связанные записи
        print(f"Удаление связанных записей для товара ID: {product_id}")
        
        media_deleted = ProductMedia.query.filter_by(product_id=product_id).delete()
        documents_deleted = ProductDocument.query.filter_by(product_id=product_id).delete()
        characteristics_deleted = ProductCharacteristic.query.filter_by(product_id=product_id).delete()
        print(f"Удалено медиа: {media_deleted}, документов: {documents_deleted}, характеристик: {characteristics_deleted}")

        # Удаляем папку с файлами
        folder_path = os.path.join(current_app.config['UPLOAD_FOLDER'], 'products', str(product_id))
        try:
            if os.path.exists(folder_path):
                shutil.rmtree(folder_path)
                print(f"Папка {folder_path} успешно удалена.")
            else:
                print(f"Папка {folder_path} не существует.")
        except Exception as e:
            print(f"Ошибка при удалении папки {folder_path}: {e}")

        # Удаляем сам товар
        print(f"Удаление товара из БД: {product.id}")
        db.session.delete(product)
        db.session.commit()
        
        print(f"Черновик ID: {product_id} успешно удален из БД")
        return jsonify({'message': 'Draft deleted successfully'})
        
    except Exception as e:
        print(f"Ошибка при удалении черновика ID {product_id}: {str(e)}")
        db.session.rollback()
        return jsonify({'error': f'Error deleting draft: {str(e)}'}), 500


# �� Финализировать черновик
@products_bp.route('/<int:product_id>/finalize', methods=['PUT'])
def finalize_product(product_id):
    try:
        logger.info(f"Начало финализации товара ID: {product_id}")
        
        # Проверяем существование товара
        product = Product.query.get_or_404(product_id)
        logger.info(f"Товар найден: {product.name} (ID: {product.id}, is_draft: {product.is_draft})")
        
        # Проверяем, что товар является черновиком
        if not product.is_draft:
            logger.warning(f"Попытка финализировать не-черновик товар ID: {product_id}")
            return jsonify({'error': 'Товар уже финализирован'}), 400
        
        data = request.json or {}
        logger.info(f"Получены данные для финализации: {list(data.keys())}")
        
        # Валидация обязательных полей
        required_fields = ['name', 'article']
        missing_fields = [field for field in required_fields if not data.get(field)]
        if missing_fields:
            logger.error(f"Отсутствуют обязательные поля: {missing_fields}")
            return jsonify({'error': f'Отсутствуют обязательные поля: {missing_fields}'}), 400
        
        # Сохраняем старые значения для логирования
        old_name = product.name
        old_slug = product.slug
        
        # Обновляем поля товара
        try:
            product.name = data.get('name', '')
            product.article = data.get('article', '')
            product.price = data.get('price', 0)
            product.wholesale_price = data.get('wholesale_price', 0)
            product.quantity = data.get('quantity', 0)
            
            # Обработка статуса
            status = data.get('status', product.status)
            if str(status) == 'no':
                status = None
            
            # Обработка бренда: используем только brand_id
            brand_id = data.get('brand_id', product.brand_id)

            if brand_id is not None and brand_id:
                # Проверяем существование бренда
                brand_obj = Brand.query.get(brand_id)
                if not brand_obj:
                    return jsonify({'error': f'Бренд с ID {brand_id} не найден'}), 400
            elif brand_id == '' or brand_id == 'no':
                brand_id = None

            product.status = status
            product.country = data.get('country', '')
            product.brand_id = brand_id
            product.description = data.get('description', '')
            product.category_id = data.get('category_id')
            # Финализация — только из админки: видимость из формы считаем
            # ручным решением (скрыт → «скрыт работником»).
            from datetime import datetime as _dt
            from services.visibility import apply_visibility, current_staff_user_id
            product.auto_visible = True
            if bool(data.get('is_visible', False)):
                product.hidden_manually = False
                product.hidden_by_user_id = None
                product.hidden_at = None
            else:
                staff_id = current_staff_user_id()
                if staff_id is not None:
                    product.hidden_manually = True
                    product.hidden_by_user_id = staff_id
                    product.hidden_at = _dt.utcnow()
                else:
                    product.auto_visible = False
            apply_visibility(product)
            
            logger.info(f"Поля товара обновлены: name='{product.name}', article='{product.article}', price={product.price}")
            
        except Exception as e:
            logger.error(f"Ошибка при обновлении полей товара: {str(e)}")
            return jsonify({'error': 'Ошибка при обновлении данных товара'}), 500
        
        # Генерируем новый slug
        try:
            product.slug = generate_unique_slug(product.name, product.id)
            logger.info(f"Slug сгенерирован: '{old_slug}' -> '{product.slug}'")
        except Exception as e:
            logger.error(f"Ошибка при генерации slug: {str(e)}")
            return jsonify({'error': 'Ошибка при генерации URL товара'}), 500
        
        # Меняем статус на финализированный
        product.is_draft = False
        
        # Сохраняем в базу данных
        try:
            db.session.commit()
            logger.info(f"Товар успешно финализирован: ID={product.id}")
            return jsonify({'message': 'Product finalized successfully', 'id': product.id})
        except Exception as e:
            logger.error(f"Ошибка при сохранении в БД: {str(e)}")
            db.session.rollback()
            return jsonify({'error': 'Ошибка при сохранении товара'}), 500
        
    except Exception as e:
        logger.error(f"Ошибка при финализации товара ID {product_id}: {str(e)}")
        db.session.rollback()
        return jsonify({'error': 'Ошибка при финализации товара'}), 500


def load_winning_warehouse_for_products(product_ids):
    """
    Возвращает {product_id: {id, name, city}} — для каждого товара тот склад,
    с которого он сейчас «продаётся»: у которого calculated_price совпадает
    с Product.price (его выбрал _apply_min_price) и есть остаток (>0).

    Если у товара несколько складов с одинаковой минимальной ценой и
    остатком — берётся первый по id (стабильно). Для товаров без
    подходящего склада ничего не возвращается.
    """
    if not product_ids:
        return {}

    # SQL: JOIN product_warehouse_cost <- warehouse, ограничиваем по
    # quantity > 0 и calculated_price = product.price. Одной строкой
    # на товар через row_number поверх (вариант портативный к PostgreSQL и SQLite).
    sql = db.text("""
        SELECT DISTINCT ON (pwc.product_id)
            pwc.product_id, w.id AS w_id, w.name AS w_name, w.city AS w_city
        FROM product_warehouse_cost pwc
        JOIN warehouse w ON w.id = pwc.warehouse_id
        JOIN product p ON p.id = pwc.product_id
        WHERE pwc.product_id = ANY(:ids)
          AND pwc.quantity > 0
          AND pwc.calculated_price IS NOT NULL
          AND pwc.calculated_price = p.price
        ORDER BY pwc.product_id, w.id
    """)
    result = {}
    rows = db.session.execute(sql, {"ids": list(product_ids)}).mappings().all()
    for row in rows:
        result[row["product_id"]] = {
            "id": row["w_id"],
            "name": row["w_name"],
            "city": row["w_city"],
        }
    return result


def load_suppliers_for_products(product_ids):
    """
    Возвращает {product_id: [{id, name}, ...]} — все уникальные поставщики
    каждого товара через product_warehouse_cost → warehouse → supplier,
    плюс legacy fallback на Product.supplier_id.

    Один SQL-запрос для всего батча — без N+1.
    """
    if not product_ids:
        return {}
    from sqlalchemy import distinct

    # Поставщики через склады
    rows = (
        db.session.query(
            ProductWarehouseCost.product_id,
            Supplier.id,
            Supplier.name,
        )
        .join(Warehouse, Warehouse.id == ProductWarehouseCost.warehouse_id)
        .join(Supplier, Supplier.id == Warehouse.supplier_id)
        .filter(ProductWarehouseCost.product_id.in_(product_ids))
        .distinct()
        .all()
    )

    result = {}
    for product_id, supplier_id, supplier_name in rows:
        result.setdefault(product_id, []).append({"id": supplier_id, "name": supplier_name})

    # Fallback: Product.supplier_id для товаров без записей в product_warehouse_cost
    legacy_rows = (
        db.session.query(Product.id, Supplier.id, Supplier.name)
        .join(Supplier, Supplier.id == Product.supplier_id)
        .filter(Product.id.in_(product_ids))
        .all()
    )
    for product_id, supplier_id, supplier_name in legacy_rows:
        existing = result.setdefault(product_id, [])
        if not any(s["id"] == supplier_id for s in existing):
            existing.append({"id": supplier_id, "name": supplier_name})

    # Сортировка по имени для стабильного порядка в UI
    for plist in result.values():
        plist.sort(key=lambda s: (s["name"] or "").lower())
    return result


def serialize_product(product, availability_status=None, product_images=None, suppliers_map=None, winning_warehouse_map=None):
    """
    Сериализует товар в словарь.

    Args:
        product: Объект Product
        availability_status: Статус наличия (опционально)
        product_images: Словарь {product_id: first_image} для оптимизации (опционально)
        suppliers_map: Словарь {product_id: [{id, name}]} для batch-загрузки (опционально)
        winning_warehouse_map: Словарь {product_id: {id, name, city}} — склад с
            минимальной ценой и остатком (опционально, batch)
    """
    # ✅ ОПТИМИЗАЦИЯ: Используем предзагруженное изображение, если доступно
    first_image = None
    if product_images is not None:
        first_image = product_images.get(product.id)
    else:
        # Fallback: загружаем изображение только если словарь не передан
        first_image = ProductMedia.query.filter_by(product_id=product.id, media_type='image') \
            .order_by(ProductMedia.order).first()

    brand_info = None
    if product.brand_id and product.brand_info:
        brand_info = {
            'id': product.brand_info.id,
            'name': product.brand_info.name,
            'country': product.brand_info.country,
            'description': product.brand_info.description,
            'image_url': product.brand_info.image_url
        }

    supplier_info = None
    # Проверяем supplier_id и наличие объекта supplier
    # Используем прямой доступ к supplier через relationship, если он загружен
    if product.supplier_id:
        try:
            # Пытаемся получить supplier через relationship
            supplier_obj = getattr(product, 'supplier', None)
            if supplier_obj:
                supplier_info = {
                    'id': supplier_obj.id,
                    'name': supplier_obj.name
                }
        except Exception:
            # Если relationship не загружен, просто не добавляем supplier_info
            # но supplier_id всё равно будет в результате
            pass

    status_value = 'no' if product.status is None else str(product.status)

    if availability_status is None:
        availability_status = availability_for(product)

    # Все поставщики товара (через product_warehouse_cost.warehouse.supplier
    # + legacy fallback). Если suppliers_map не передан — на лету одним
    # запросом для одного товара.
    if suppliers_map is not None:
        suppliers_list = suppliers_map.get(product.id) or []
    else:
        suppliers_list = load_suppliers_for_products([product.id]).get(product.id, [])

    # Склад с минимальной ценой и остатком — для отображения admin/system
    # «120 000 ₸ (Equip Алматы)»
    if winning_warehouse_map is not None:
        winning_warehouse = winning_warehouse_map.get(product.id)
    else:
        winning_warehouse = load_winning_warehouse_for_products([product.id]).get(product.id)

    # Viewer-флаги: гостю/обычному клиенту не отдаём supplier/wholesale,
    # оптовик видит wholesale_price, staff — всё. Централизовано в
    # utils/public_viewer, чтобы нельзя было случайно утечь в новом роуте.
    from utils.public_viewer import get_public_viewer_flags
    can_see_supplier, can_see_wholesale = get_public_viewer_flags()

    # winning_warehouse содержит имя склада/города поставщика («Equip Алматы»),
    # поэтому его тоже скрываем от того, кому не положено видеть поставщика.
    safe_winning_warehouse = winning_warehouse if can_see_supplier else None

    product_data = {
        'id': product.id,
        'name': product.name,
        'slug': product.slug,
        'article': product.article,
        'price': product.price,
        'wholesale_price': product.wholesale_price if can_see_wholesale else None,
        'quantity': product.quantity,
        'status': status_value,
        'is_visible': product.is_visible,
        'is_draft': product.is_draft,
        'country': product.country,
        'brand_id': product.brand_id,
        'brand_info': brand_info,
        'supplier_id': product.supplier_id if can_see_supplier else None,
        'supplier_name': (supplier_info.get('name') if supplier_info else None) if can_see_supplier else None,
        'supplier': supplier_info if can_see_supplier else None,
        'suppliers': suppliers_list if can_see_supplier else [],
        'winning_warehouse': safe_winning_warehouse,
        'description': product.description,
        'category_id': product.category_id,
        'category': product.category.name if product.category else None,
        'image': first_image.url if first_image else None,
        'availability_status': availability_status
    }
    if can_see_supplier:
        # Сотрудникам — почему товар скрыт и кем (бейджик «СКРЫТ» / фильтр
        # «Скрыт работником» в админке).
        # В списках — кэш скрытых категорий (без запроса на каждый товар).
        from services.visibility import visibility_info, hidden_category_ids
        product_data.update(visibility_info(product, hidden_category_ids()))

    return product_data


@products_bp.route('/bulk', methods=['GET'])
def get_products_bulk():
    ids_param = request.args.get('ids', '')
    if not ids_param:
        return jsonify([])

    try:
        id_list = [int(id_str) for id_str in ids_param.split(',') if id_str.strip()]
    except ValueError:
        return jsonify({'error': 'Некорректный список идентификаторов'}), 400

    if not id_list:
        return jsonify([])

    # ✅ ОПТИМИЗАЦИЯ: Загружаем товары с relationships
    products = Product.query.options(
        joinedload(Product.brand_info),
        joinedload(Product.status_info),
        joinedload(Product.category),
        joinedload(Product.supplier)
    ).filter(Product.id.in_(id_list)).all()
    
    # ✅ ОПТИМИЗАЦИЯ: Загружаем все изображения одним запросом
    product_ids = [p.id for p in products]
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
    
    availability_statuses = ProductAvailabilityStatus.query.filter_by(active=True).order_by(ProductAvailabilityStatus.order).all()
    prefetch_delivery_rows([p.id for p in products])
    index_map = {product_id: index for index, product_id in enumerate(id_list)}

    suppliers_map = load_suppliers_for_products([p.id for p in products])
    winning_warehouse_map = load_winning_warehouse_for_products([p.id for p in products])

    serialized_items = []
    for product in products:
        availability_status = availability_for(product, availability_statuses)
        serialized_items.append((
            index_map.get(product.id, len(id_list)),
            serialize_product(product, availability_status, product_images, suppliers_map, winning_warehouse_map)
        ))

    serialized_items.sort(key=lambda item: item[0])
    return jsonify([item[1] for item in serialized_items])


@products_bp.route('/articles-map', methods=['GET'])
def get_articles_map():
    """
    Лёгкий эндпоинт {article: id} для всех товаров.

    Используется внешними импортами (Equip / BIO) для bootstrap-фазы:
    при старте миграции мы хотим понять, какой equip-товар какому
    pospro-товару соответствует, не таская через сеть полные карточки.

    Один SQL `SELECT id, article` + JSON-сериализация — для 50 тыс
    товаров это ~2 MB ответа и доли секунды. Зову раз за миграцию.

    Артикулы дедуплицированы (article unique в БД), но на всякий случай
    последний выигрывает (не должно быть кейса).
    """
    rows = db.session.query(Product.id, Product.article).all()
    return jsonify({article: pid for pid, article in rows if article})


@products_bp.route('/', methods=['GET'])
def get_products():
    try:
        page = request.args.get('page', type=int)
        per_page = request.args.get('per_page', type=int)
        search = request.args.get('search', type=str, default='').strip()
        category_param = request.args.get('category_id')
        status_param = request.args.get('status')
        brand_param = request.args.get('brand')
        supplier_param = request.args.get('supplier')
        visibility_param = request.args.get('visibility')
        quantity_param = request.args.get('quantity')
        price_param = request.args.get('price')

        query = Product.query

        if search:
            # Smart-search идентичный публичному /products/search:
            # 1) пробуем точную фразу по name+article
            # 2) если 0 матчей и в запросе >1 токена — fallback на AND
            #    по каждому токену (находит «Polair 110» в «Шкаф Polair CV110-G»)
            # 3) cap токенов 5 — больше осмысленных запросов не бывает
            phrase_filter = db.or_(
                Product.name.ilike(f'%{search}%'),
                Product.article.ilike(f'%{search}%'),
            )
            phrase_q = query.filter(phrase_filter)
            if phrase_q.with_entities(Product.id).limit(1).first() is not None:
                query = phrase_q
            else:
                tokens = [t for t in re.split(r'\s+', search) if t]
                if len(tokens) > 1:
                    tokens = tokens[:5]
                    tok_q = query
                    for t in tokens:
                        tok_q = tok_q.filter(db.or_(
                            Product.name.ilike(f'%{t}%'),
                            Product.article.ilike(f'%{t}%'),
                        ))
                    query = tok_q
                else:
                    query = phrase_q  # один токен → пустой результат, как было

        if category_param:
            if category_param == 'no-category':
                query = query.filter(Product.category_id.is_(None))
            else:
                try:
                    category_id_int = int(category_param)
                    # Recursive CTE: включаем товары самой категории и
                    # всех её потомков — иначе выбор родительской без
                    # подкатегорий фильтрует почти пусто.
                    from sqlalchemy import text
                    rows = db.session.execute(text("""
                        WITH RECURSIVE cat_tree AS (
                            SELECT id FROM category WHERE id = :root
                            UNION
                            SELECT c.id FROM category c JOIN cat_tree t ON c.parent_id = t.id
                        )
                        SELECT id FROM cat_tree
                    """), {"root": category_id_int}).all()
                    descendant_ids = [r[0] for r in rows]
                    if descendant_ids:
                        query = query.filter(Product.category_id.in_(descendant_ids))
                    else:
                        query = query.filter(Product.category_id == category_id_int)
                except (TypeError, ValueError):
                    pass

        if status_param:
            if status_param == 'no-status':
                query = query.filter(Product.status.is_(None))
            else:
                try:
                    status_id = int(status_param)
                    query = query.filter(Product.status == status_id)
                except (TypeError, ValueError):
                    pass

        if brand_param:
            if brand_param in ('no', 'no-brand'):
                query = query.filter(Product.brand_id.is_(None))
            else:
                brand_id = None
                try:
                    brand_id = int(brand_param)
                except (TypeError, ValueError):
                    brand_obj = Brand.query.filter_by(name=brand_param).first()
                    if brand_obj:
                        brand_id = brand_obj.id
                if brand_id:
                    query = query.filter(Product.brand_id == brand_id)

        # Фильтр по поставщику. Один товар может физически числиться у
        # нескольких поставщиков (есть запись product_warehouse_cost на
        # складах разных suppliers — например тот же холодильник у BIO и
        # у Equip). Поэтому фильтр идёт через EXISTS-подзапрос по складам,
        # а не по полю Product.supplier_id (там — «основной поставщик с
        # минимальной ценой», нужен для бэйджа на сайте, не для фильтрации).
        if supplier_param:
            if supplier_param == 'no-supplier':
                # Товары без единой записи product_warehouse_cost ИЛИ без
                # привязки к поставщику. Используем and-условие через
                # отсутствие любого склада с supplier_id, плюс NULL в
                # Product.supplier_id для legacy-товаров.
                has_any_supplier_warehouse = (
                    db.session.query(ProductWarehouseCost.id)
                    .join(Warehouse, Warehouse.id == ProductWarehouseCost.warehouse_id)
                    .filter(ProductWarehouseCost.product_id == Product.id)
                    .filter(Warehouse.supplier_id.isnot(None))
                    .exists()
                )
                query = query.filter(
                    db.and_(
                        ~has_any_supplier_warehouse,
                        Product.supplier_id.is_(None),
                    )
                )
            else:
                try:
                    supplier_id = int(supplier_param)
                except (TypeError, ValueError):
                    supplier_id = None
                if supplier_id:
                    has_warehouse_of_supplier = (
                        db.session.query(ProductWarehouseCost.id)
                        .join(Warehouse, Warehouse.id == ProductWarehouseCost.warehouse_id)
                        .filter(ProductWarehouseCost.product_id == Product.id)
                        .filter(Warehouse.supplier_id == supplier_id)
                        .exists()
                    )
                    query = query.filter(
                        db.or_(
                            Product.supplier_id == supplier_id,  # legacy / товары без складов
                            has_warehouse_of_supplier,
                        )
                    )

        if visibility_param == 'true':
            query = query.filter(Product.is_visible.is_(True))
        elif visibility_param == 'false':
            query = query.filter(Product.is_visible.is_(False))
        elif visibility_param == 'manual':
            # «Скрыт работником» — отдельный показатель от «Скрыт»
            query = query.filter(Product.hidden_manually.is_(True))

        if quantity_param == 'true':
            query = query.filter(Product.quantity > 0)
        elif quantity_param == 'false':
            query = query.filter(Product.quantity <= 0)

        # Фильтр по цене: 'gt0' — больше нуля (есть цена),
        # 'eq0' — ровно ноль (нет цены/без формулы).
        if price_param == 'gt0':
            query = query.filter(Product.price > 0)
        elif price_param == 'eq0':
            query = query.filter(Product.price <= 0)

        # ✅ ОПТИМИЗАЦИЯ: Добавляем joinedload для relationships
        query = query.options(
            joinedload(Product.brand_info),
            joinedload(Product.status_info),
            joinedload(Product.category),
            joinedload(Product.supplier)
        ).order_by(Product.id.desc())

        if per_page:
            per_page = max(1, min(per_page, 200))
            current_page = max(1, page or 1)
            # paginate(...) сам делает COUNT внутри — не дублируем явным
            # query.count() выше: на большой выборке с фильтром COUNT —
            # самая дорогая часть запроса, зачем платить дважды.
            pagination = query.paginate(page=current_page, per_page=per_page, error_out=False)
            products = pagination.items
            total_count = pagination.total
            total_pages = pagination.pages if pagination.pages else 1
            # Если страница вышла за пределы — paginate сам вернёт пустой
            # items, current_page оставляем как просили (фронт сам сбросит)
            if current_page > total_pages and total_pages > 0:
                current_page = total_pages
            
            # ✅ ОПТИМИЗАЦИЯ: Загружаем все изображения одним запросом
            product_ids = [p.id for p in products]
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
            
            availability_statuses = ProductAvailabilityStatus.query.filter_by(active=True).order_by(ProductAvailabilityStatus.order).all()
            prefetch_delivery_rows([p.id for p in products])
            suppliers_map = load_suppliers_for_products([p.id for p in products])
            winning_warehouse_map = load_winning_warehouse_for_products([p.id for p in products])
            result = [
                serialize_product(
                    product,
                    availability_status=availability_for(product, availability_statuses),
                    product_images=product_images,
                    suppliers_map=suppliers_map,
                    winning_warehouse_map=winning_warehouse_map,
                ) for product in products
            ]
            return jsonify({
                'products': result,
                'page': current_page,
                'per_page': per_page,
                'total_pages': total_pages,
                'total_count': total_count
            })

        products = query.all()

        # ✅ ОПТИМИЗАЦИЯ: Загружаем все изображения одним запросом для всех товаров
        product_ids = [p.id for p in products]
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

        suppliers_map = load_suppliers_for_products(product_ids)
        winning_warehouse_map = load_winning_warehouse_for_products(product_ids)
        prefetch_delivery_rows(product_ids)
        result = [serialize_product(product, product_images=product_images, suppliers_map=suppliers_map, winning_warehouse_map=winning_warehouse_map) for product in products]
        return jsonify(result)

    except Exception as e:
        logger.error(f"Error getting products list: {str(e)}")
        return jsonify({'error': 'Ошибка получения товаров'}), 500


# 🔹 Получить товар по slug
@products_bp.route('/<string:slug>', methods=['GET'])
def get_product_by_slug(slug):
    product = Product.query.options(
        joinedload(Product.brand_info),
        joinedload(Product.status_info),
        joinedload(Product.category),
        joinedload(Product.supplier)
    ).filter_by(slug=slug).first_or_404()

    # Скрытый товар гостю/клиенту не отдаём (по ссылке middleware Next
    # уводит на категорию 301/302 — services/redirects). Сотрудник видит.
    if not product.is_visible:
        from utils.public_viewer import get_public_viewer_flags
        if not get_public_viewer_flags()[0]:
            return jsonify({'error': 'Товар не найден'}), 404

    first_image = ProductMedia.query.filter_by(product_id=product.id, media_type='image') \
        .order_by(ProductMedia.order).first()

    # ✅ ОПТИМИЗАЦИЯ: Загружаем все характеристики одним запросом
    characteristics = ProductCharacteristic.query.filter_by(product_id=product.id).all()
    
    # Собираем все ID характеристик из справочника
    characteristic_ids = []
    for c in characteristics:
        try:
            characteristic_id = int(c.key) if c.key else None
            if characteristic_id:
                characteristic_ids.append(characteristic_id)
        except (ValueError, TypeError):
            pass
    
    # ✅ ОПТИМИЗАЦИЯ: Загружаем все характеристики из справочника одним запросом
    characteristics_map = {}
    if characteristic_ids:
        from models.characteristics_list import CharacteristicsList
        characteristics_list = CharacteristicsList.query.filter(CharacteristicsList.id.in_(characteristic_ids)).all()
        characteristics_map = {ch.id: ch for ch in characteristics_list}
    
    characteristics_data = []
    for c in characteristics:
        # Получаем данные из справочника характеристик по ID из поля key
        try:
            characteristic_id = int(c.key) if c.key else None
        except (ValueError, TypeError):
            characteristic_id = None
            
        if characteristic_id:
            characteristic_info = characteristics_map.get(characteristic_id)
            if characteristic_info:
                characteristics_data.append({
                    'id': c.id,
                    'key': characteristic_info.characteristic_key,
                    'value': c.value,
                    'sort_order': c.sort_order,
                    'unit_of_measurement': characteristic_info.unit_of_measurement or ''
                })

    # 🖼️ Все медиафайлы
    media = ProductMedia.query.filter_by(product_id=product.id).order_by(ProductMedia.order).all()
    media_data = [{
        'id': m.id,
        'media_type': m.media_type,
        'url': m.url,
        'order': m.order
    } for m in media]

    # 📄 Документы
    documents = ProductDocument.query.filter_by(product_id=product.id, file_type='doc').all()
    documents_data = [{
        'id': d.id,
        'filename': d.filename,
        'url': d.url,
        'file_type': d.file_type,
        'mime_type': d.mime_type
    } for d in documents]

    # ⚙️ Драйверы
    drivers = ProductDocument.query.filter_by(product_id=product.id, file_type='driver').all()
    drivers_data = [{
        'id': d.id,
        'filename': d.filename,
        'url': d.url,
        'file_type': d.file_type,
        'mime_type': d.mime_type
    } for d in drivers]

    # Получаем информацию о бренде
    brand_info = None
    if product.brand_id and product.brand_info:
        brand_info = {
            'id': product.brand_info.id,
            'name': product.brand_info.name,
            'country': product.brand_info.country,
            'description': product.brand_info.description,
            'image_url': product.brand_info.image_url
        }

    # Получаем информацию о поставщике
    supplier_info = None
    # Проверяем supplier_id и наличие объекта supplier
    if product.supplier_id:
        try:
            # Пытаемся получить supplier через relationship
            supplier_obj = getattr(product, 'supplier', None)
            if supplier_obj:
                supplier_info = {
                    'id': supplier_obj.id,
                    'name': supplier_obj.name
                }
        except Exception:
            # Если relationship не загружен, просто не добавляем supplier_info
            # но supplier_id всё равно будет в результате
            pass

    # Все поставщики у которых товар физически числится (через
    # product_warehouse_cost.warehouse.supplier) + legacy fallback.
    # Используем для отображения "BIO, Equip" на карточке.
    suppliers_list = load_suppliers_for_products([product.id]).get(product.id, [])
    winning_warehouse = load_winning_warehouse_for_products([product.id]).get(product.id)

    # Viewer-флаги — гостю/обычному клиенту не отдаём поставщика и закупочную
    # цену. См. utils/public_viewer.
    from utils.public_viewer import get_public_viewer_flags
    can_see_supplier, can_see_wholesale = get_public_viewer_flags()

    result = {
        'id': product.id,
        'name': product.name,
        'slug': product.slug,
        'article': product.article,
        'price': product.price,
        'wholesale_price': product.wholesale_price if can_see_wholesale else None,
        'quantity': product.quantity,
        'status': 'no' if product.status is None else str(product.status),
        'is_visible': product.is_visible,
        'country': product.country,
        'brand_id': product.brand_id,
        'brand_info': brand_info,  # Полная информация о бренде
        'supplier_id': product.supplier_id if can_see_supplier else None,  # ID поставщика
        'supplier': supplier_info if can_see_supplier else None,  # Полная информация о поставщике
        'suppliers': suppliers_list if can_see_supplier else [],  # Все поставщики у которых товар на складах
        'winning_warehouse': winning_warehouse if can_see_supplier else None,  # Склад — тоже раскрывает поставщика
        'description': product.description,
        'category_id': product.category_id,
        'image': first_image.url if first_image else None,

        # Новые поля:
        'characteristics': characteristics_data,
        'media': media_data,
        'documents': documents_data,
        'drivers': drivers_data,
        # Статус наличия + срок поставки считаем на сервере: гостю
        # supplier_id не отдаём, а без него фронт не мог выбрать бейджик
        # поставщика.
        'availability_status': availability_for(product),
    }
    if can_see_supplier:
        from services.visibility import visibility_info
        result.update(visibility_info(product))

    return jsonify(result)


# 🔹 Создать товар (не черновик)
@products_bp.route('/', methods=['POST'])
def create_product():
    try:
        logger.info("Начало создания товара")
        data = request.json or {}
        logger.info(f"Получены данные: {list(data.keys())}")

        # Обработка статуса
        status = data.get('status')
        if str(status) == 'no':
            status = None
        
        # Обработка бренда: используем только brand_id
        brand_id = data.get('brand_id')
        
        # Если передан brand_id, проверяем существование бренда
        if brand_id:
            brand_obj = Brand.query.get(brand_id)
            if not brand_obj:
                return jsonify({'error': f'Бренд с ID {brand_id} не найден'}), 400

        supplier_id = data.get('supplier_id')
        if supplier_id in (None, '', 'no-supplier'):
            supplier_id = None
        elif supplier_id is not None:
            try:
                supplier_id = int(supplier_id)
            except (TypeError, ValueError):
                return jsonify({'error': 'Некорректный идентификатор поставщика'}), 400
            if supplier_id:
                supplier_obj = Supplier.query.get(supplier_id)
                if not supplier_obj:
                    return jsonify({'error': f'Поставщик с ID {supplier_id} не найден'}), 400

        name = data.get('name', '')
        logger.info(f"Создание slug для товара: '{name}'")
        
        try:
            slug = generate_unique_slug(name)
            logger.info(f"Slug сгенерирован: '{slug}'")
        except Exception as e:
            logger.error(f"Ошибка при генерации slug: {str(e)}")
            return jsonify({'error': 'Ошибка при генерации URL товара'}), 500

        # Резолвинг категории: либо готовый category_id (админский путь),
        # либо category_path=["Родитель","Дочка","Внучка"] + category_source
        # ('bio'/'equip'/None). Второй путь предпочтителен для воркеров —
        # избавляет их от танца с get/create категории (см. плановую
        # доку сравнительно в services/category_resolver.py).
        category_id = data.get('category_id')
        if not category_id:
            category_path = data.get('category_path')
            if isinstance(category_path, list) and category_path:
                try:
                    from services.category_resolver import resolve_category_path
                    category_source = data.get('category_source')
                    category_id = resolve_category_path(category_source, category_path)
                except Exception as e:
                    logger.error(f"Ошибка резолва category_path: {e}")
                    db.session.rollback()
                    return jsonify({'error': f'Ошибка резолва категории: {e}'}), 400

        product = Product(
            name=name,
            article=data.get('article', ''),
            slug=slug,
            price=data.get('price', 0),
            wholesale_price=data.get('wholesale_price', 0),
            quantity=data.get('quantity', 0),
            status=status,
            is_visible=True,
            auto_visible=True,
            hidden_manually=False,
            country=data.get('country', ''),
            brand_id=brand_id,
            supplier_id=supplier_id,
            description=data.get('description', ''),
            category_id=category_id,
            is_draft=False
        )
        from services.visibility import set_requested_visibility, apply_visibility, is_manual_request
        set_requested_visibility(product, bool(data.get('is_visible', True)), manual=is_manual_request())
        # Товар в новой (скрытой) категории от синхронизации сразу скрыт.
        apply_visibility(product)

        logger.info(f"Товар создан в памяти: name='{product.name}', article='{product.article}'")
        
        db.session.add(product)
        db.session.commit()
        
        logger.info(f"Товар успешно сохранен в БД: ID={product.id}")
        return jsonify({'message': 'Product created', 'id': product.id}), 201
        
    except Exception as e:
        logger.error(f"Ошибка при создании товара: {str(e)}")
        db.session.rollback()
        return jsonify({'error': 'Ошибка при создании товара'}), 500


# 🔹 Обновить товар
@products_bp.route('/<int:product_id>', methods=['PUT'])
def update_product(product_id):
    try:
        logger.info(f"Начало обновления товара ID: {product_id}")
        product = Product.query.get_or_404(product_id)
        data = request.json or {}
        logger.info(f"Получены данные для обновления: {list(data.keys())}")

        # Обработка статуса
        status = data.get('status', product.status)
        if str(status) == 'no':
            status = None
        
        # Обработка бренда: используем только brand_id
        brand_id = data.get('brand_id', product.brand_id)
        
        if brand_id is not None and brand_id:
            # Проверяем существование бренда
            brand_obj = Brand.query.get(brand_id)
            if not brand_obj:
                return jsonify({'error': f'Бренд с ID {brand_id} не найден'}), 400
        elif brand_id == '' or brand_id == 'no':
            brand_id = None

        supplier_id = data.get('supplier_id', getattr(product, 'supplier_id', None))
        if supplier_id in ('', 'no-supplier'):
            supplier_id = None
        elif supplier_id is not None:
            try:
                supplier_id = int(supplier_id)
            except (TypeError, ValueError):
                return jsonify({'error': 'Некорректный идентификатор поставщика'}), 400
            if supplier_id:
                supplier_obj = Supplier.query.get(supplier_id)
                if not supplier_obj:
                    return jsonify({'error': f'Поставщик с ID {supplier_id} не найден'}), 400

        new_name = data.get('name', product.name)
        if new_name != product.name:
            logger.info(f"Изменение названия товара: '{product.name}' -> '{new_name}'")
            try:
                product.slug = generate_unique_slug(new_name, product.id)
                logger.info(f"Новый slug сгенерирован: '{product.slug}'")
            except Exception as e:
                logger.error(f"Ошибка при генерации slug: {str(e)}")
                return jsonify({'error': 'Ошибка при генерации URL товара'}), 500

        product.name = new_name
        product.article = data.get('article', product.article)
        product.price = data.get('price', product.price)
        product.wholesale_price = data.get('wholesale_price', product.wholesale_price)
        product.quantity = data.get('quantity', product.quantity)
        product.status = status
        product.brand_id = brand_id
        if hasattr(product, 'supplier_id'):
            product.supplier_id = supplier_id
        product.country = data.get('country', product.country)
        product.description = data.get('description', product.description)
        product.category_id = data.get('category_id', product.category_id)

        # Видимость — через services/visibility: ручное решение сотрудника
        # (заголовок от админки) vs мнение автоматики (воркеры). Итог
        # пересчитывается с учётом выключенных категорий.
        from services.visibility import (
            set_requested_visibility, apply_visibility, is_manual_request, visibility_info,
        )
        if 'is_visible' in data:
            set_requested_visibility(product, bool(data['is_visible']), manual=is_manual_request())
        apply_visibility(product)

        logger.info(f"Поля товара обновлены: name='{product.name}', article='{product.article}'")

        db.session.commit()
        logger.info(f"Товар успешно обновлен: ID={product.id}")
        return jsonify({
            'message': 'Product updated',
            'id': product.id,
            'is_visible': bool(product.is_visible),
            **visibility_info(product),
        })
        
    except Exception as e:
        logger.error(f"Ошибка при обновлении товара ID {product_id}: {str(e)}")
        db.session.rollback()
        return jsonify({'error': 'Ошибка при обновлении товара'}), 500


# 🔹 Воркеры поставщиков: «товар жив / не жив у меня» пачкой.
# Итоговая видимость = жив хотя бы у одного поставщика, с учётом ручного
# скрытия и выключенных категорий (services/visibility).
@products_bp.route('/supplier-status', methods=['POST'])
def update_supplier_statuses():
    if not _is_system_user():
        return jsonify({'error': 'Нет доступа'}), 403
    data = request.get_json(silent=True) or {}
    try:
        supplier_id = int(data.get('supplier_id'))
    except (TypeError, ValueError):
        return jsonify({'error': 'supplier_id обязателен'}), 400
    if not Supplier.query.get(supplier_id):
        return jsonify({'error': f'Поставщик {supplier_id} не найден'}), 400
    items = data.get('items') or []
    if not isinstance(items, list):
        return jsonify({'error': 'items должен быть списком'}), 400
    if len(items) > 5000:
        return jsonify({'error': 'Не больше 5000 позиций за запрос'}), 400
    from services.visibility import upsert_supplier_statuses
    try:
        n = upsert_supplier_statuses(supplier_id, items)
        db.session.commit()
    except Exception as e:
        db.session.rollback()
        logger.error(f"supplier-status error: {e}")
        return jsonify({'error': 'Ошибка сохранения статусов поставщика'}), 500
    return jsonify({'success': True, 'updated': n})


# 🔹 Разбивка видимости одного товара (для админки)
@products_bp.route('/<int:product_id>/visibility', methods=['GET'])
def get_product_visibility(product_id):
    if not _is_system_user():
        return jsonify({'error': 'Нет доступа'}), 403
    from services.visibility import visibility_info
    from models.product_supplier_status import ProductSupplierStatus
    product = Product.query.get_or_404(product_id)
    rows = ProductSupplierStatus.query.filter_by(product_id=product_id).all()
    names = {s.id: s.name for s in Supplier.query.filter(
        Supplier.id.in_([r.supplier_id for r in rows] or [-1])).all()}
    return jsonify({
        'id': product.id,
        'is_visible': bool(product.is_visible),
        **visibility_info(product),
        'suppliers': [{**r.to_dict(), 'supplier_name': names.get(r.supplier_id)} for r in rows],
    })


# 🔹 Удалить товар + папку
@products_bp.route('/<int:product_id>', methods=['DELETE'])
def delete_product(product_id):
    try:
        print(f"Начало удаления товара ID: {product_id}")
        
        product = Product.query.get_or_404(product_id)
        print(f"Товар найден: {product.name} (ID: {product.id})")

        # Удаляем связанные записи
        print(f"Удаление связанных записей для товара ID: {product_id}")
        
        media_deleted = ProductMedia.query.filter_by(product_id=product_id).delete(synchronize_session=False)
        documents_deleted = ProductDocument.query.filter_by(product_id=product_id).delete(synchronize_session=False)
        characteristics_deleted = ProductCharacteristic.query.filter_by(product_id=product_id).delete(synchronize_session=False)
        favorites_deleted = Favorite.query.filter_by(product_id=product_id).delete(synchronize_session=False)
        cart_deleted = Cart.query.filter_by(product_id=product_id).delete(synchronize_session=False)
        # Закупки/остатки на складах: без этого DELETE упадёт по FK
        warehouse_costs_deleted = ProductWarehouseCost.query.filter_by(product_id=product_id).delete(synchronize_session=False)

        # Для заказов не удаляем записи, а устанавливаем product_id в NULL
        # Это сохраняет историю заказов (название, цена, артикул уже сохранены в OrderItem)
        order_items_updated = OrderItem.query.filter_by(product_id=product_id).update(
            {OrderItem.product_id: None},
            synchronize_session=False
        )
        print(f"Удалено медиа: {media_deleted}, документов: {documents_deleted}, характеристик: {characteristics_deleted}, избранного: {favorites_deleted}, корзины: {cart_deleted}, складов: {warehouse_costs_deleted}, обновлено заказов: {order_items_updated}")

        # Удаляем папку с файлами
        folder_path = os.path.join(current_app.config['UPLOAD_FOLDER'], 'products', str(product_id))
        try:
            if os.path.exists(folder_path):
                shutil.rmtree(folder_path)
                print(f"Папка {folder_path} успешно удалена.")
            else:
                print(f"Папка {folder_path} не существует.")
        except Exception as e:
            print(f"Ошибка при удалении папки {folder_path}: {e}")

        # Удаляем сам товар
        print(f"Удаление товара из БД: {product.id}")
        db.session.delete(product)
        db.session.commit()
        
        print(f"Товар ID: {product_id} успешно удален из БД")
        return jsonify({'message': 'Product deleted'})
        
    except Exception as e:
        print(f"Ошибка при удалении товара ID {product_id}: {str(e)}")
        import traceback
        traceback.print_exc()
        db.session.rollback()
        return jsonify({'error': f'Error deleting product: {str(e)}'}), 500

@products_bp.route('/brand-match', methods=['GET'])
def brand_match():
    """
    Определяет, совпадает ли поисковый запрос с названием бренда, и
    возвращает саму карточку бренда + количество товаров у него.

    Нужен для UX-подсказки: юзер вводит `MHW-3BOMBER`, поиск товаров
    находит один товар с таким именем и «прячет» 171 остальной товар
    того же бренда. Фронт этим endpoint'ом рисует блок «Открыть бренд
    → N товаров» над результатами.

    Query params:
      q — обязательный, минимум 2 символа
      limit — максимум карточек (default 3)

    Возвращает `{"brands": [...]}`. Сначала exact-match (case-insensitive),
    если ничего — prefix-match. count учитывает только видимые не-draft
    товары (для не-system юзера).
    """
    q = (request.args.get('q') or '').strip()
    if len(q) < 2:
        return jsonify({'brands': []}), 200
    limit = min(request.args.get('limit', 3, type=int), 10)

    show_hidden = _is_system_user()
    q_lower = q.lower()

    # Exact-match первым; если ничего — prefix. Не смешиваем чтобы точное
    # совпадение всегда шло вперёд.
    exact = Brand.query.filter(func.lower(Brand.name) == q_lower).all()
    matches = exact
    if not matches:
        matches = (
            Brand.query
            .filter(func.lower(Brand.name).like(f'{q_lower}%'))
            .order_by(func.length(Brand.name).asc(), Brand.name.asc())
            .limit(limit)
            .all()
        )

    if not matches:
        return jsonify({'brands': []}), 200

    # Считаем товары одним IN-запросом.
    ids = [b.id for b in matches]
    count_q = (
        db.session.query(Product.brand_id, func.count(Product.id))
        .filter(Product.brand_id.in_(ids), Product.is_draft == False)
    )
    if not show_hidden:
        count_q = count_q.filter(Product.is_visible == True)
    counts = dict(count_q.group_by(Product.brand_id).all())

    out = []
    for b in matches[:limit]:
        out.append({
            'id': b.id,
            'name': b.name,
            'country': b.country,
            'image_url': b.image_url,
            'product_count': int(counts.get(b.id, 0)),
        })
    return jsonify({'brands': out}), 200


@products_bp.route('/search', methods=['GET'])
def search_products():
    """
    Поиск товаров с фильтрами.

    Принцип работы:
    - Smart-search по названию (см. apply_text_search ниже):
      1. Сначала ищем точный substring всей фразы (Product.name ILIKE '%q%')
      2. Если 0 результатов и токенов >1 — разбиваем на токены и ищем
         AND по каждому в имени (находит «Polair 110» в «Шкаф Polair CV110-G»)
      ускорено через GIN trigram-индекс на product.name
    - Фильтры: category_id, brand_id, pmin/pmax (по цене)
    - Можно комбинировать (q + category_id, q + brand_id и т.п.)
    - Если ни одного из (q, category_id, brand_id) не передано — пустой
      ответ (нечего искать).
    - Скрытые товары видит только system-юзер.

    Серверная пагинация и facets:
    - ?page=N&per_page=M — отдаём страницу карточек (default per_page=20)
    - ?with_facets=1 — добавляет в ответ агрегаты для UI-фильтров.
      Counts «честные» (с учётом других фильтров кроме своего), считаются
      по полному отфильтрованному набору, не по странице. Это значит:
      выбрав бренд X, в категориях увидишь «сколько товаров бренда X
      в каждой категории», но в брендах список считается БЕЗ фильтра
      бренда — иначе там был бы виден только X.
    - ?with_count=1 — короткий вариант: возвращает только total_count
      без facets (для случаев когда фильтры не нужны).

    Форматы ответа:
    - Базовый (без with_count/with_facets/page): legacy-массив items
      (старый код не сломается).
    - С with_count/with_facets/page: объект
      {items, total_count, facets?, page?, per_page?}.
    """
    query = request.args.get('q', '').strip()
    category_id = request.args.get('category_id', type=int)
    brand_id = request.args.get('brand_id', type=int)
    # Множественные ID через CSV (`?category_ids=1,2,3`). Используются когда
    # юзер выбрал несколько чек-боксов фильтра. Если переданы — старые
    # category_id/brand_id игнорируются.
    def _csv_ids(name):
        raw = (request.args.get(name) or '').strip()
        if not raw:
            return []
        out = []
        for piece in raw.split(','):
            piece = piece.strip()
            if not piece:
                continue
            try:
                out.append(int(piece))
            except ValueError:
                pass
        return out
    category_ids = _csv_ids('category_ids')
    brand_ids = _csv_ids('brand_ids')
    limit_param = request.args.get('limit', type=int)
    page = request.args.get('page', type=int)
    per_page = request.args.get('per_page', type=int)
    pmin = request.args.get('pmin', type=float)
    pmax = request.args.get('pmax', type=float)
    with_count = request.args.get('with_count', '').strip() in ('1', 'true', 'yes')
    with_facets = request.args.get('with_facets', '').strip() in ('1', 'true', 'yes')

    # При page/per_page включается «пагинированный» режим — ответ всегда объектом.
    paginated = page is not None or per_page is not None
    if paginated:
        page = max(1, page or 1)
        per_page = max(1, min(per_page or 20, 100))

    structured_response = with_count or with_facets or paginated

    def empty_response():
        if structured_response:
            return jsonify({
                'items': [],
                'total_count': 0,
                **({'facets': {'categories': [], 'brands': [], 'price_min': 0, 'price_max': 0}} if with_facets else {}),
                **({'page': page, 'per_page': per_page} if paginated else {}),
            })
        return jsonify([])

    # Должен быть хотя бы один критерий — иначе возвращать всё
    # бессмысленно (это не каталог), отдадим пустой массив.
    if not query and not category_id and not brand_id and not category_ids and not brand_ids:
        return empty_response()

    show_hidden = _is_system_user()

    def apply_text_search(q_obj, q_text: str):
        """Smart-search по Product.name.
        Сначала пробуем точный substring всей фразы; если 0 матчей и
        в запросе >1 токена — fallback на AND по токенам.
        Возвращает query с применённым фильтром.
        """
        phrase_q = q_obj.filter(Product.name.ilike(f'%{q_text}%'))
        if phrase_q.with_entities(Product.id).limit(1).first() is not None:
            return phrase_q
        tokens = [t for t in re.split(r'\s+', q_text) if t]
        if len(tokens) <= 1:
            return phrase_q  # пусто, нечего fallback'ать
        tokens = tokens[:5]
        tok_q = q_obj
        for t in tokens:
            tok_q = tok_q.filter(Product.name.ilike(f'%{t}%'))
        return tok_q

    # Базовый query без category/brand/price-фильтров — отсюда стартуют
    # и финальный query, и каждый facet (свой со своим вычитанием).
    base_query = Product.query.filter(Product.is_draft == False)
    if not show_hidden:
        base_query = base_query.filter(Product.is_visible == True)
    if query:
        base_query = apply_text_search(base_query, query)

    # Resolve category descendants — для каждой выбранной категории берём
    # её ветку. Plural `category_ids` имеет приоритет над singular
    # `category_id` (UI с чек-боксами шлёт plural).
    effective_category_ids = list(category_ids) if category_ids else ([category_id] if category_id else [])
    descendant_ids = None
    if effective_category_ids:
        descendant_ids_q = db.session.execute(db.text("""
            WITH RECURSIVE cat_tree AS (
                SELECT id FROM category WHERE id = ANY(:roots)
                UNION ALL
                SELECT c.id FROM category c
                JOIN cat_tree t ON c.parent_id = t.id
            )
            SELECT id FROM cat_tree
        """), {"roots": effective_category_ids})
        descendant_ids = [row[0] for row in descendant_ids_q]
        if not descendant_ids:
            descendant_ids = effective_category_ids  # категории не существуют — фильтр даст пусто

    # Plural brand_ids приоритет над singular.
    effective_brand_ids = list(brand_ids) if brand_ids else ([brand_id] if brand_id else [])

    def apply_category(q_obj):
        if descendant_ids:
            return q_obj.filter(Product.category_id.in_(descendant_ids))
        return q_obj

    def apply_brand(q_obj):
        if effective_brand_ids:
            return q_obj.filter(Product.brand_id.in_(effective_brand_ids))
        return q_obj

    def apply_price(q_obj):
        if pmin is not None:
            q_obj = q_obj.filter(Product.price >= pmin)
        if pmax is not None:
            q_obj = q_obj.filter(Product.price <= pmax)
        return q_obj

    # Финальный query — все фильтры применены. Используется и для total_count,
    # и для постраничной выгрузки items. Total считаем ДО joinedload — иначе
    # left join'ы могут раздуть count.
    search_query = apply_price(apply_brand(apply_category(base_query)))

    total_count = None
    if with_count or with_facets or paginated:
        total_count = search_query.with_entities(func.count(Product.id)).scalar() or 0

    # Eager loading для финального set'а. На facet-запросах не нужны.
    search_query = search_query.options(
        joinedload(Product.brand_info),
        joinedload(Product.status_info),
        joinedload(Product.category),
    )

    # Facets. Каждый считается БЕЗ своего фильтра, но с учётом остальных —
    # «честные» counts (что увижу если переключусь на другой бренд при
    # текущей категории).
    facets = None
    if with_facets:
        # categories facet — без category-фильтра
        cat_q = apply_price(apply_brand(base_query))
        cat_rows = (cat_q
            .join(Category, Category.id == Product.category_id)
            .with_entities(Category.id, Category.name, func.count(Product.id))
            .group_by(Category.id, Category.name)
            .order_by(Category.name)
            .all())
        # brands facet — без brand-фильтра
        brand_q = apply_price(apply_category(base_query))
        brand_rows = (brand_q
            .join(Brand, Brand.id == Product.brand_id)
            .with_entities(Brand.id, Brand.name, func.count(Product.id))
            .group_by(Brand.id, Brand.name)
            .order_by(Brand.name)
            .all())
        # price min/max — без price-фильтра
        price_q = apply_brand(apply_category(base_query))
        price_row = price_q.with_entities(
            func.min(Product.price), func.max(Product.price)
        ).first()
        facets = {
            'categories': [{'id': r[0], 'name': r[1], 'count': r[2]} for r in cat_rows],
            'brands': [{'id': r[0], 'name': r[1], 'count': r[2]} for r in brand_rows],
            'price_min': float(price_row[0]) if price_row and price_row[0] is not None else 0,
            'price_max': float(price_row[1]) if price_row and price_row[1] is not None else 0,
        }

    # Пагинация / limit для items.
    if paginated:
        offset = (page - 1) * per_page
        search_query = search_query.order_by(Product.id).limit(per_page).offset(offset)
    elif limit_param is not None:
        search_query = search_query.limit(min(limit_param, 100000))
    elif category_id or brand_id:
        pass  # без лимита — отдать всё (legacy)
    else:
        search_query = search_query.limit(500)  # legacy cap для чистого текстового поиска

    products = search_query.all()
    
    # ✅ ОПТИМИЗАЦИЯ: Загружаем все изображения одним запросом
    product_ids = [p.id for p in products]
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
    
    # ✅ Загружаем все правила статусов наличия ОДИН раз (вместо HTTP-вызова на каждый товар)
    availability_statuses = ProductAvailabilityStatus.query.filter_by(active=True).order_by(ProductAvailabilityStatus.order).all()
    prefetch_delivery_rows([p.id for p in products])


    from utils.public_viewer import get_public_viewer_flags
    can_see_supplier, can_see_wholesale = get_public_viewer_flags()

    result = []
    for p in products:
        first_image = product_images.get(p.id)

        # Получаем информацию о бренде
        brand_info = None
        if p.brand_id and p.brand_info:
            brand_info = {
                'id': p.brand_info.id,
                'name': p.brand_info.name,
                'country': p.brand_info.country
            }

        # Получаем информацию о категории
        category_info = None
        if p.category_id and p.category:
            category_info = {
                'id': p.category.id,
                'name': p.category.name,
                'slug': getattr(p.category, 'slug', None)
            }

        # Получаем статус товара (объект с name, background_color, text_color)
        status_dict = None
        if p.status_info:
            status_dict = p.status_info.to_dict()

        result.append({
            'id': p.id,
            'name': p.name,
            'slug': p.slug,
            'article': p.article,
            'price': p.price,
            'wholesale_price': p.wholesale_price if can_see_wholesale else None,
            'quantity': p.quantity,
            'status': status_dict,
            'is_visible': p.is_visible,
            'country': p.country,
            'brand_id': p.brand_id,
            'brand_info': brand_info,
            'supplier_id': p.supplier_id if can_see_supplier else None,
            'supplier_name': (p.supplier.name if p.supplier else None) if can_see_supplier else None,
            'description': p.description,
            'category_id': p.category_id,
            'category': category_info,
            'image': first_image.url if first_image else None,
            'availability_status': availability_for(p, availability_statuses)
        })

    if structured_response:
        out = {
            'items': result,
            'total_count': total_count if total_count is not None else len(result),
        }
        if with_facets and facets is not None:
            out['facets'] = facets
        if paginated:
            out['page'] = page
            out['per_page'] = per_page
        return jsonify(out)
    return jsonify(result)

@products_bp.route('/brand/<string:brand_name>', methods=['GET'])
def get_products_by_brand(brand_name):
    """Получить товары по бренду"""
    try:
        show_hidden = _is_system_user()
        from utils.public_viewer import get_public_viewer_flags
        can_see_supplier, can_see_wholesale = get_public_viewer_flags()
        # Декодируем название бренда из URL
        import urllib.parse
        brand_name = urllib.parse.unquote(brand_name)

        # Пытаемся найти бренд по названию или ID
        brand_obj = None
        try:
            # Если это число, пытаемся найти по ID
            brand_id = int(brand_name)
            brand_obj = Brand.query.get(brand_id)
        except ValueError:
            # Если не число, ищем по названию
            # URL может прийти с «старым» именем бренда (kayman/KAYMAN/Кобор…);
            # ищем по нормализованной форме case-insensitive, чтобы после
            # миграции /brand/kayman и /brand/Kayman вели в одно и то же.
            _name_norm = normalize_brand_name(brand_name)
            brand_obj = Brand.query.filter(func.lower(Brand.name) == _name_norm.lower()).first()
        
        if not brand_obj:
            return jsonify({
                'brand': None,
                'products': [],
                'total_count': 0,
                'error': 'Бренд не найден'
            }), 404
        
        # ✅ ОПТИМИЗАЦИЯ: Загружаем товары с relationships
        query = Product.query.options(
            joinedload(Product.brand_info),
            joinedload(Product.status_info),
            joinedload(Product.category)
        ).filter(
            Product.brand_id == brand_obj.id,
            Product.is_draft == False
        )
        if not show_hidden:
            query = query.filter(Product.is_visible == True)
        products = query.all()

        # ✅ ОПТИМИЗАЦИЯ: Загружаем все изображения одним запросом
        product_ids = [p.id for p in products]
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
        
        result = []
        for p in products:
            first_image = product_images.get(p.id)
            
            # Получаем информацию о бренде
            brand_info = None
            if p.brand_id and p.brand_info:
                brand_info = {
                    'id': p.brand_info.id,
                    'name': p.brand_info.name,
                    'country': p.brand_info.country,
                    'description': p.brand_info.description,
                    'image_url': p.brand_info.image_url
                }
            
            result.append({
                'id': p.id,
                'name': p.name,
                'slug': p.slug,
                'article': p.article,
                'price': p.price,
                'wholesale_price': p.wholesale_price if can_see_wholesale else None,
                'quantity': p.quantity,
                'status': 'no' if p.status is None else str(p.status),
                'is_visible': p.is_visible,
                'country': p.country,
                'brand_id': p.brand_id,
                'brand_info': brand_info,  # Добавляем brand_info
                'brand': brand_info,
                'supplier_id': p.supplier_id if can_see_supplier else None,
                'supplier_name': (p.supplier.name if p.supplier else None) if can_see_supplier else None,
                'description': p.description,
                'category_id': p.category_id,
                'image': first_image.url if first_image else None
            })

        return jsonify({
            'brand': {
                'id': brand_obj.id,
                'name': brand_obj.name,
                'country': brand_obj.country
            },
            'products': result,
            'total_count': len(result)
        })
    except Exception as e:
        logger.error(f"Error getting products by brand {brand_name}: {str(e)}")
        return jsonify({'error': 'Ошибка получения товаров по бренду'}), 500

@products_bp.route('/brand/<string:brand_name>/detailed', methods=['GET'])
def get_products_by_brand_detailed(brand_name):
    """Получить товары по бренду с полной информацией (статус, бренд, категория)"""
    try:
        show_hidden = _is_system_user()
        from utils.public_viewer import get_public_viewer_flags
        can_see_supplier, can_see_wholesale = get_public_viewer_flags()
        # Декодируем название бренда из URL
        import urllib.parse
        brand_name = urllib.parse.unquote(brand_name)
        
        # Импортируем необходимые модели
        from models.status import Status
        from models.brand import Brand
        from models.category import Category
        
        # Пытаемся найти бренд по названию или ID
        brand_obj = None
        try:
            # Если это число, пытаемся найти по ID
            brand_id = int(brand_name)
            brand_obj = Brand.query.get(brand_id)
        except ValueError:
            # Если не число, ищем по названию
            # URL может прийти с «старым» именем бренда (kayman/KAYMAN/Кобор…);
            # ищем по нормализованной форме case-insensitive, чтобы после
            # миграции /brand/kayman и /brand/Kayman вели в одно и то же.
            _name_norm = normalize_brand_name(brand_name)
            brand_obj = Brand.query.filter(func.lower(Brand.name) == _name_norm.lower()).first()
        
        if not brand_obj:
            return jsonify({
                'brand': None,
                'products': [],
                'total_count': 0,
                'error': 'Бренд не найден'
            }), 404
        
        # Параметры пагинации
        page = request.args.get('page', default=1, type=int) or 1
        per_page = request.args.get('per_page', default=20, type=int) or 20
        per_page = max(1, min(per_page, 100))

        # Базовый набор — товары бренда; от него считаются и список, и
        # счётчики фильтров (как на странице категории, п.210–211).
        base_query = Product.query.filter(
            Product.brand_id == brand_obj.id,
            Product.is_draft == False
        )
        if not show_hidden:
            base_query = base_query.filter(Product.is_visible == True)
        search_q = (request.args.get('search') or '').strip()
        if search_q:
            base_query = base_query.filter(Product.name.ilike(f'%{search_q}%'))
        from services.category_filters import parse_filters, apply_filters, build_facets
        filters = parse_filters(request.args)
        with_facets = request.args.get('with_facets', '').strip() in ('1', 'true', 'yes')

        query = apply_filters(base_query, filters).options(
            joinedload(Product.brand_info),
            joinedload(Product.status_info),
            joinedload(Product.category)
        )
        sort_by = request.args.get('sort', '')
        # Цена 0 = «по запросу» — в конец при сортировке по цене
        _no_price = case((func.coalesce(Product.price, 0) <= 0, 1), else_=0)
        if sort_by == 'price_asc':
            query = query.order_by(_no_price, Product.price.asc())
        elif sort_by == 'price_desc':
            query = query.order_by(_no_price, Product.price.desc())
        elif sort_by == 'name':
            query = query.order_by(Product.name.asc())
        else:
            query = query.order_by(Product.id.desc())

        total_count = query.count()
        total_pages = math.ceil(total_count / per_page) if total_count else 0

        if total_pages and page > total_pages:
            page = total_pages
        if page < 1:
            page = 1

        products = query.offset((page - 1) * per_page).limit(per_page).all()
        availability_statuses = ProductAvailabilityStatus.query.filter_by(active=True).order_by(ProductAvailabilityStatus.order).all()
        prefetch_delivery_rows([p.id for p in products])

        # ✅ ОПТИМИЗАЦИЯ: Загружаем все изображения одним запросом
        product_ids = [p.id for p in products]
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

        result = []
        for p in products:
            first_image = product_images.get(p.id)
            
            # Получаем информацию о статусе
            status_info = None
            if p.status and p.status_info:
                    status_info = {
                    'id': p.status_info.id,
                    'name': p.status_info.name,
                    'background_color': p.status_info.background_color,
                    'text_color': p.status_info.text_color
                    }
            
            # Получаем информацию о бренде из relationship
            brand_info = None
            if p.brand_id and p.brand_info:
                brand_info = {
                    'id': p.brand_info.id,
                    'name': p.brand_info.name,
                    'country': p.brand_info.country,
                    'description': p.brand_info.description,
                    'image_url': p.brand_info.image_url
                }
            
            # Получаем информацию о категории
            category_info = None
            if p.category_id and p.category:
                    category_info = {
                    'id': p.category.id,
                    'name': p.category.name,
                    'slug': p.category.slug,
                    'description': p.category.description,
                    'image_url': p.category.image_url
                    }
            
            # Получаем статус наличия на основе таблицы
            availability_status = availability_for(p, availability_statuses)

            result.append({
                'id': p.id,
                'name': p.name,
                'slug': p.slug,
                'article': p.article,
                'price': p.price,
                'wholesale_price': p.wholesale_price if can_see_wholesale else None,
                'quantity': p.quantity,
                'is_visible': p.is_visible,
                'description': p.description,
                'category_id': p.category_id,
                'image_url': first_image.url if first_image else None,
                'status': status_info,
                'brand_id': p.brand_id,
                'brand_info': brand_info,
                'brand': brand_info,
                'supplier_id': p.supplier_id if can_see_supplier else None,
                'supplier_name': (p.supplier.name if p.supplier else None) if can_see_supplier else None,
                'category': category_info,
                'availability_status': availability_status
            })

        return jsonify({
            'brand': {
                'id': brand_obj.id,
                'name': brand_obj.name,
                'country': brand_obj.country,
                'description': brand_obj.description,
                'image_url': brand_obj.image_url
            },
            'products': result,
            'total_count': total_count,
            'page': page,
            'per_page': per_page,
            'total_pages': total_pages,
            **({'facets': build_facets(base_query, filters, with_categories=True)} if with_facets else {}),
        })
    except Exception as e:
        logger.error(f"Error getting detailed products by brand {brand_name}: {str(e)}")
        return jsonify({'error': 'Ошибка получения детальной информации о товарах по бренду'}), 500

@products_bp.route('/brand/<string:brand_name>/categories', methods=['GET'])
def get_categories_by_brand(brand_name):
    """Получить категории товаров по бренду для фильтрации"""
    try:
        show_hidden = _is_system_user()
        # Декодируем название бренда из URL
        import urllib.parse
        brand_name = urllib.parse.unquote(brand_name)
        
        # Получаем уникальные категории товаров по бренду
        from models.category import Category
        
        # Пытаемся найти бренд по названию или ID
        brand_obj = None
        try:
            brand_id = int(brand_name)
            brand_obj = Brand.query.get(brand_id)
        except ValueError:
            # URL может прийти с «старым» именем бренда (kayman/KAYMAN/Кобор…);
            # ищем по нормализованной форме case-insensitive, чтобы после
            # миграции /brand/kayman и /brand/Kayman вели в одно и то же.
            _name_norm = normalize_brand_name(brand_name)
            brand_obj = Brand.query.filter(func.lower(Brand.name) == _name_norm.lower()).first()
        
        if not brand_obj:
            return jsonify({'categories': []})
        
        # Подзапрос для получения ID категорий товаров данного бренда
        cat_query = db.session.query(Product.category_id).filter(
            Product.brand_id == brand_obj.id,
            Product.is_draft == False,
            Product.category_id.isnot(None)
        )
        if not show_hidden:
            cat_query = cat_query.filter(Product.is_visible == True)
        category_ids = cat_query.distinct().all()

        category_ids = [cat_id[0] for cat_id in category_ids]

        if not category_ids:
            return jsonify({'categories': []})

        # Получаем категории
        categories = Category.query.filter(Category.id.in_(category_ids)).all()

        result = []
        for cat in categories:
            # Подсчитываем количество товаров в каждой категории для данного бренда
            count_query = Product.query.filter(
                Product.brand_id == brand_obj.id,
                Product.category_id == cat.id,
                Product.is_draft == False
            )
            if not show_hidden:
                count_query = count_query.filter(Product.is_visible == True)
            product_count = count_query.count()

            result.append({
                'id': cat.id,
                'name': cat.name,
                'slug': cat.slug,
                'parent_id': cat.parent_id,
                'description': cat.description,
                'image_url': cat.image_url,
                'order': cat.order,
                'product_count': product_count
            })
        
        # Сортируем по количеству товаров (по убыванию)
        result.sort(key=lambda x: x['product_count'], reverse=True)
        
        return jsonify({
            'brand': {
                'id': brand_obj.id,
                'name': brand_obj.name,
                'country': brand_obj.country
            },
            'categories': result
        })
    except Exception as e:
        logger.error(f"Error getting categories by brand {brand_name}: {str(e)}")
        return jsonify({'error': 'Ошибка получения категорий по бренду'}), 500

@products_bp.route('/brand/<string:brand_name>/filter', methods=['GET'])
def get_products_by_brand_and_category(brand_name):
    """Получить товары по бренду с фильтрацией по категории"""
    try:
        show_hidden = _is_system_user()
        from utils.public_viewer import get_public_viewer_flags
        can_see_supplier, can_see_wholesale = get_public_viewer_flags()
        # Декодируем название бренда из URL
        import urllib.parse
        brand_name = urllib.parse.unquote(brand_name)
        
        # Пытаемся найти бренд по названию или ID
        brand_obj = None
        try:
            brand_id = int(brand_name)
            brand_obj = Brand.query.get(brand_id)
        except ValueError:
            # URL может прийти с «старым» именем бренда (kayman/KAYMAN/Кобор…);
            # ищем по нормализованной форме case-insensitive, чтобы после
            # миграции /brand/kayman и /brand/Kayman вели в одно и то же.
            _name_norm = normalize_brand_name(brand_name)
            brand_obj = Brand.query.filter(func.lower(Brand.name) == _name_norm.lower()).first()
        
        if not brand_obj:
            return jsonify({
                'brand': None,
                'products': [],
                'total_count': 0,
                'error': 'Бренд не найден'
            }), 404
        
        # Получаем параметры фильтрации
        category_param = request.args.get('category_id')
        category_id_value = None
        page = request.args.get('page', default=1, type=int) or 1
        per_page = request.args.get('per_page', default=20, type=int) or 20
        per_page = max(1, min(per_page, 100))
        
        # ✅ ОПТИМИЗАЦИЯ: Базовый запрос с relationships
        query = Product.query.options(
            joinedload(Product.brand_info),
            joinedload(Product.status_info),
            joinedload(Product.category)
        ).filter(
            Product.brand_id == brand_obj.id,
            Product.is_draft == False
        )
        if not show_hidden:
            query = query.filter(Product.is_visible == True)

        # Добавляем фильтр по категории, если указан
        if category_param:
            if category_param == 'no-category':
                query = query.filter(Product.category_id.is_(None))
                category_id_value = None
            else:
                try:
                    category_id_int = int(category_param)
                    query = query.filter(Product.category_id == category_id_int)
                    category_id_value = category_id_int
                except (TypeError, ValueError):
                    pass
        
        query = query.order_by(Product.id.desc())

        total_count = query.count()
        total_pages = math.ceil(total_count / per_page) if total_count else 0

        if total_pages and page > total_pages:
            page = total_pages
        if page < 1:
            page = 1

        products = query.offset((page - 1) * per_page).limit(per_page).all()
        availability_statuses = ProductAvailabilityStatus.query.filter_by(active=True).order_by(ProductAvailabilityStatus.order).all()
        prefetch_delivery_rows([p.id for p in products])

        # ✅ ОПТИМИЗАЦИЯ: Загружаем все изображения одним запросом
        product_ids = [p.id for p in products]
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

        result = []
        from models.status import Status

        for p in products:
            first_image = product_images.get(p.id)
            
            # Получаем информацию о бренде
            brand_info = None
            if p.brand_id and p.brand_info:
                brand_info = {
                    'id': p.brand_info.id,
                    'name': p.brand_info.name,
                    'country': p.brand_info.country,
                    'description': p.brand_info.description,
                    'image_url': p.brand_info.image_url
                }
            
            status_info = None
            if p.status and p.status_info:
                    status_info = {
                    'id': p.status_info.id,
                    'name': p.status_info.name,
                    'background_color': p.status_info.background_color,
                    'text_color': p.status_info.text_color
                    }
            availability_status = availability_for(p, availability_statuses)

            result.append({
                'id': p.id,
                'name': p.name,
                'slug': p.slug,
                'article': p.article,
                'price': p.price,
                'wholesale_price': p.wholesale_price if can_see_wholesale else None,
                'quantity': p.quantity,
                'status': status_info,
                'is_visible': p.is_visible,
                'country': p.country,
                'brand_id': p.brand_id,
                'brand_info': brand_info,
                'supplier_id': p.supplier_id if can_see_supplier else None,
                'supplier_name': (p.supplier.name if p.supplier else None) if can_see_supplier else None,
                'description': p.description,
                'category_id': p.category_id,
                'image': first_image.url if first_image else None,
                'availability_status': availability_status
            })
        
        return jsonify({
            'brand': {
                'id': brand_obj.id,
                'name': brand_obj.name,
                'country': brand_obj.country
            },
            'category_id': category_id_value,
            'products': result,
            'total_count': total_count,
            'page': page,
            'per_page': per_page,
            'total_pages': total_pages
        })
    except Exception as e:
        logger.error(f"Error filtering products by brand {brand_name}: {str(e)}")
        return jsonify({'error': 'Ошибка фильтрации товаров'}), 500
