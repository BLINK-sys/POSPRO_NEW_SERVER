from datetime import datetime

from extensions import db


class ProductSupplierStatus(db.Model):
    """Мнение конкретного поставщика о товаре: жив он у него или нет.

    Воркер каждого поставщика пишет только свои строки. Итоговая
    автоматическая видимость товара = жив хотя бы у одного поставщика
    (services/visibility.recompute_auto_from_suppliers).
    """
    __tablename__ = 'product_supplier_status'

    product_id = db.Column(db.Integer, db.ForeignKey('product.id', ondelete='CASCADE'), primary_key=True)
    supplier_id = db.Column(db.Integer, db.ForeignKey('supplier.id', ondelete='CASCADE'), primary_key=True)
    is_alive = db.Column(db.Boolean, nullable=False, default=True)
    # Код причины, напр. 'missing', 'no_stock_no_order', 'parts_group', 'no_dims'
    reason = db.Column(db.String(64), nullable=True)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)

    def to_dict(self):
        return {
            'product_id': self.product_id,
            'supplier_id': self.supplier_id,
            'is_alive': self.is_alive,
            'reason': self.reason,
            'updated_at': self.updated_at.isoformat() if self.updated_at else None,
        }
