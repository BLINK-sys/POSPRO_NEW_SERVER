from extensions import db


class ProductAvailabilityStatus(db.Model):
    __tablename__ = 'product_availability_statuses'

    id = db.Column(db.Integer, primary_key=True)
    status_name = db.Column(db.String(255), nullable=False)  # Название статуса
    condition_operator = db.Column(db.String(10), nullable=False)  # Оператор: '>', '<', '='
    condition_value = db.Column(db.Integer, nullable=False)  # Значение для сравнения
    background_color = db.Column(db.String(7), nullable=False, default='#ffffff')  # Цвет фона в HEX
    text_color = db.Column(db.String(7), nullable=False, default='#000000')  # Цвет текста в HEX
    order = db.Column(db.Integer, default=0)  # Порядок сортировки
    active = db.Column(db.Boolean, default=True)  # Активен ли статус
    supplier_id = db.Column(db.Integer, db.ForeignKey('supplier.id', ondelete='SET NULL'), nullable=True)  # Поставщик
    # Конкретный склад поставщика. NULL = все склады поставщика.
    warehouse_id = db.Column(db.Integer, db.ForeignKey('warehouse.id', ondelete='SET NULL'), nullable=True)
    # Формат срока при включённом «Поступлении»: 'range' → «Под заказ, 8–11 дней»,
    # 'date' → «Ожидается — 10.12.2026».
    delivery_format = db.Column(db.String(10), nullable=False, default='range', server_default='range')

    # Режим «Поступление»: шильдик дополняется датой ожидаемого поступления
    # (сегодня + arrival_days). Условие срабатывания (operator/value) остаётся
    # как было — это просто другой формат отображения, не альтернативное правило.
    # arrival_days хранится в днях; nullable чтобы поле не было обязательным для
    # обычных (не-arrival) статусов.
    is_arrival_status = db.Column(db.Boolean, nullable=False, default=False, server_default='false')
    arrival_days = db.Column(db.Integer, nullable=True)

    supplier = db.relationship('Supplier', backref='availability_statuses', lazy=True)
    warehouse = db.relationship('Warehouse', lazy=True)

    def to_dict(self):
        """Полный dict — для админки (CRM, где редактируются статусы)."""
        return {
            'id': self.id,
            'status_name': self.status_name,
            'condition_operator': self.condition_operator,
            'condition_value': self.condition_value,
            'background_color': self.background_color,
            'text_color': self.text_color,
            'order': self.order,
            'active': self.active,
            'supplier_id': self.supplier_id,
            'supplier_name': self.supplier.name if self.supplier else None,
            'warehouse_id': self.warehouse_id,
            'warehouse_name': self.warehouse.name if self.warehouse else None,
            'is_arrival_status': bool(self.is_arrival_status),
            'arrival_days': self.arrival_days,
            'delivery_format': self.delivery_format or 'range',
        }

    def to_public_dict(self):
        """Публичный dict — без supplier_id/supplier_name. Используется в
        payload товара, который может уйти гостю. Иначе `availability_status`
        раскрывает связь «этот бейдж от такого-то поставщика» (SEO-утечка).
        """
        return {
            'id': self.id,
            'status_name': self.status_name,
            'condition_operator': self.condition_operator,
            'condition_value': self.condition_value,
            'background_color': self.background_color,
            'text_color': self.text_color,
            'order': self.order,
            'active': self.active,
            'is_arrival_status': bool(self.is_arrival_status),
            'arrival_days': self.arrival_days,
            'delivery_format': self.delivery_format or 'range',
        }

    def get_formula_display(self):
        """Возвращает отображаемую формулу"""
        return f"Если кол-во товара \"{self.condition_operator} {self.condition_value}\" то статус \"{self.status_name}\""

    def check_condition(self, quantity):
        """Проверяет условие для заданного количества"""
        if self.condition_operator == '>':
            return quantity > self.condition_value
        elif self.condition_operator == '<':
            return quantity < self.condition_value
        elif self.condition_operator == '=':
            return quantity == self.condition_value
        elif self.condition_operator == '>=':
            return quantity >= self.condition_value
        elif self.condition_operator == '<=':
            return quantity <= self.condition_value
        return False
