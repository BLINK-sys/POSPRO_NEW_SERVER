"""Утилита для определения, что viewer публичного эндпоинта имеет право видеть.

Требование SEO-аудита 24.11: поле `supplier_id`/`supplier_name`/`supplier`/
`suppliers` и `wholesale_price` не должны уходить гостю даже в сыром JSON.
Проверка одна во всём бэке — здесь, — чтобы нельзя было случайно отдать
поставщика в новом публичном роуте.

Правила:
- staff (admin/system) → видит и поставщика, и оптовую цену
- wholesale-клиент → видит только оптовую цену
- обычный client и guest → ничего из этого

Возвращается кортеж `(can_see_supplier, can_see_wholesale)` без отдельных
классов/объектов, чтобы использование в payload-словарях было дешёвым.
"""
from flask_jwt_extended import verify_jwt_in_request, get_jwt, get_jwt_identity


def get_public_viewer_flags() -> tuple[bool, bool]:
    try:
        verify_jwt_in_request(optional=True)
        claims = get_jwt() or {}
        role = claims.get('role')
        if role in ('admin', 'system'):
            return True, True
        if role == 'client':
            uid = get_jwt_identity()
            if uid:
                from models.user import User
                u = User.query.get(uid)
                if u and u.is_wholesale:
                    return False, True
        return False, False
    except Exception:
        return False, False
