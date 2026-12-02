from flask import Blueprint, jsonify, request
from models.product_availability_status import ProductAvailabilityStatus

public_product_availability_statuses_bp = Blueprint('public_product_availability_statuses', __name__)


# 🔹 Получить статус для товара по количеству (публичный эндпоинт)
@public_product_availability_statuses_bp.route('/product-availability-statuses/check/<int:quantity>', methods=['GET'])
def get_status_for_quantity(quantity):
    try:
        supplier_id = request.args.get('supplier_id', default=None, type=int)
        warehouse_id = request.args.get('warehouse_id', default=None, type=int)

        # Получаем активные статусы, отсортированные по порядку
        statuses = ProductAvailabilityStatus.query.filter_by(active=True).order_by(ProductAvailabilityStatus.order).all()

        # Склад → поставщик «все склады» → общий. Отдаём to_public_dict() —
        # без supplier_id/supplier_name статуса (SEO-аудит 24.11).
        from services.availability import pick_status
        status = pick_status(statuses, quantity, supplier_id, warehouse_id)
        if status is not None:
            return jsonify({
                'status': status.to_public_dict(),
                'formula': status.get_formula_display()
            })

        # Если не найден подходящий статус, возвращаем null
        return jsonify({'status': None, 'formula': None})

    except Exception as e:
        return jsonify({'error': f'Ошибка получения статуса: {str(e)}'}), 500

