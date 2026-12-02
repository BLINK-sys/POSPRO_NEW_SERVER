from extensions import db
from datetime import datetime


class ProductWarehouseCost(db.Model):
    __tablename__ = 'product_warehouse_cost'

    id = db.Column(db.Integer, primary_key=True)
    product_id = db.Column(db.Integer, db.ForeignKey('product.id'), nullable=False)
    warehouse_id = db.Column(db.Integer, db.ForeignKey('warehouse.id'), nullable=False)
    cost_price = db.Column(db.Float, nullable=False)
    quantity = db.Column(db.Integer, nullable=False, default=0, server_default='0')
    calculated_price = db.Column(db.Float, nullable=True)
    calculated_delivery = db.Column(db.Float, nullable=True)
    # Себестоимость без маржи — результат WarehouseFormula.cost_formula.
    # Используется только для отображения в модалке «Остатки» товара,
    # дальше нигде не учитывается. NULL = формула не настроена / не считалась.
    calculated_cost_no_margin = db.Column(db.Float, nullable=True)
    calculated_at = db.Column(db.DateTime, nullable=True)
    # Свободный текст-комментарий менеджера к конкретному складу-себестоимости.
    # Например «отгрузка только под заказ», «цена держится до 30.07» и т.п.
    # Редактируется через модалку «Примечание» в форме товара.
    note = db.Column(db.Text, nullable=True)
    # Срок поставщика для «под заказ» (заполняют воркеры): дни до отгрузки
    # (Equip delivery_time, BIO deliveryTime) и дата прихода партии (BIO receiptDate).
    lead_days = db.Column(db.Integer, nullable=True)
    receipt_date = db.Column(db.Date, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.now)
    updated_at = db.Column(db.DateTime, default=datetime.now, onupdate=datetime.now)

    product = db.relationship('Product', backref='warehouse_costs', lazy='joined')

    __table_args__ = (
        db.UniqueConstraint('product_id', 'warehouse_id', name='uq_product_warehouse'),
    )

    def to_dict(self):
        return {
            'id': self.id,
            'product_id': self.product_id,
            'product_name': self.product.name if self.product else None,
            'product_article': self.product.article if self.product else None,
            'product_slug': self.product.slug if self.product else None,
            'warehouse_id': self.warehouse_id,
            'cost_price': self.cost_price,
            'quantity': self.quantity,
            'calculated_price': self.calculated_price,
            'calculated_delivery': self.calculated_delivery,
            'calculated_cost_no_margin': self.calculated_cost_no_margin,
            'calculated_at': self.calculated_at.isoformat() if self.calculated_at else None,
            'note': self.note,
            'lead_days': self.lead_days,
            'receipt_date': self.receipt_date.isoformat() if self.receipt_date else None,
            'created_at': self.created_at.isoformat() if self.created_at else None,
            'updated_at': self.updated_at.isoformat() if self.updated_at else None
        }
