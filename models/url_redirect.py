from datetime import datetime

from extensions import db


class UrlRedirect(db.Model):
    """Явный редирект «старый адрес → новый» (301/302).

    Пишут: скрипты нового дерева категорий, слияние/удаление категорий,
    админка вручную, импорт старых адресов Битрикса. Редиректы скрытых
    товаров и выключенных категорий в таблице НЕ хранятся — они
    вычисляются на лету (services/redirects.build_redirect_map).
    """
    __tablename__ = 'url_redirect'

    id = db.Column(db.Integer, primary_key=True)
    # Путь с ведущим и завершающим слэшем, без домена и query: /category/x/
    source = db.Column(db.String(1024), nullable=False, unique=True, index=True)
    target = db.Column(db.String(1024), nullable=False)
    code = db.Column(db.SmallInteger, nullable=False, default=301, server_default='301')
    # bitrix | category_merge | category_delete | new_tree | manual
    reason = db.Column(db.String(32), nullable=False, default='manual', server_default='manual')
    note = db.Column(db.String(255), nullable=True)
    created_by_user_id = db.Column(db.Integer, db.ForeignKey('system_users.id', ondelete='SET NULL'), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    hits = db.Column(db.Integer, nullable=False, default=0, server_default='0')
    last_hit_at = db.Column(db.DateTime, nullable=True)

    def to_dict(self):
        return {
            'id': self.id,
            'source': self.source,
            'target': self.target,
            'code': self.code,
            'reason': self.reason,
            'note': self.note,
            'created_by_user_id': self.created_by_user_id,
            'created_at': self.created_at.isoformat() if self.created_at else None,
            'hits': self.hits or 0,
            'last_hit_at': self.last_hit_at.isoformat() if self.last_hit_at else None,
        }
