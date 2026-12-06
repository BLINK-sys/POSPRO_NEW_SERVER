"""ProductFilterValue — значения товара для фильтров каталога (п.211 SEO-ТЗ).

Производная от product_characteristic: синонимы ключей BIO/Equip сведены к
одному названию, габариты разложены на ширину/глубину/высоту, числа
приведены к одному виду, служебные ключи отброшены. Строит и обновляет
services/filter_values.py; руками не писать.
"""
from extensions import db


class ProductFilterValue(db.Model):
    __tablename__ = 'product_filter_value'

    id = db.Column(db.Integer, primary_key=True)
    product_id = db.Column(db.Integer, db.ForeignKey('product.id', ondelete='CASCADE'), nullable=False)
    key = db.Column(db.String(255), nullable=False)
    value = db.Column(db.String(255), nullable=False)
    value_num = db.Column(db.Float, nullable=True)

    __table_args__ = (
        db.Index('idx_pfv_product', 'product_id'),
        db.Index('idx_pfv_key_value', 'key', 'value'),
        db.Index('idx_pfv_key_num', 'key', 'value_num'),
    )
