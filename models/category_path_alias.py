"""
CategoryPathAlias — «полный путь категории у поставщика → наша категория».

Зачем, если есть category_alias. Тот хранит связь по уровням: имя под
НАШИМ родителем. После перестройки дерева (SEO-ТЗ 24.11, этап 3) наши
родители переименованы, перенесены и слиты, а одинаковые имена из разных
веток поставщика («Аксессуары» под «Тепловым» и под «Холодильным»)
сталкиваются под одним родителем. Полный путь поставщика от перестройки
не зависит и однозначен (п.3.4 ТЗ: различать по полному пути).

Резолвер (services/category_resolver.py) смотрит сюда первым. Слияние и
удаление категорий перевешивают category_id (routes/category_aliases.py,
routes/categories.py), поэтому путь всегда ведёт в живую категорию.

path_key — нормализованный путь: имена в нижнем регистре, пробелы
схлопнуты, разделитель « > ». См. make_path_key().
"""

from datetime import datetime
import re
from typing import Iterable

from sqlalchemy import Index, UniqueConstraint
from extensions import db


_WS = re.compile(r'\s+')


def make_path_key(path: Iterable[str]) -> str:
    parts = [_WS.sub(' ', (p or '').strip()).lower() for p in path]
    return ' > '.join(p for p in parts if p)


class CategoryPathAlias(db.Model):
    __tablename__ = 'category_path_alias'

    id = db.Column(db.Integer, primary_key=True)
    source = db.Column(db.String(32), nullable=False)          # 'bio' / 'equip'
    path_key = db.Column(db.String(1000), nullable=False)
    category_id = db.Column(db.Integer, db.ForeignKey('category.id', ondelete='CASCADE'), nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)

    __table_args__ = (
        UniqueConstraint('source', 'path_key', name='uq_category_path_alias_source_key'),
        Index('idx_category_path_alias_category', 'category_id'),
    )

    def to_dict(self):
        return {
            'id': self.id,
            'source': self.source,
            'path_key': self.path_key,
            'category_id': self.category_id,
            'created_at': self.created_at.isoformat() if self.created_at else None,
        }
