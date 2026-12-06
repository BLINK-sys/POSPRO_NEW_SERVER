"""
Полная пересборка product_filter_value (значения фильтров каталога, п.211)
из характеристик товаров. Безопасно запускать повторно.

Дальше таблица поддерживается сама: роуты характеристик пересобирают
значения товара после каждой записи (services/filter_values.safe_rebuild).
Пересобрать всё нужно после правки правил в services/filter_values.py.

Запуск:
    cd pospro_new_server
    python -u -m scripts.rebuild_filter_values
"""
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import app  # noqa: E402
from extensions import db  # noqa: E402
from models.product import Product  # noqa: E402
from services.filter_values import rebuild_products  # noqa: E402

BATCH = 2000


def main():
    with app.app_context():
        ids = [pid for (pid,) in db.session.query(Product.id).order_by(Product.id).all()]
        t0 = time.time()
        total = 0
        for k in range(0, len(ids), BATCH):
            total += rebuild_products(ids[k:k + BATCH])
            db.session.commit()
            print(f'  {min(k + BATCH, len(ids))}/{len(ids)} товаров, значений {total}', flush=True)
        print(f'Готово: товаров {len(ids)}, значений фильтров {total}, {time.time() - t0:.0f} с')


if __name__ == '__main__':
    main()
