"""
Одноразовая миграция существующих брендов по правилам SEO-аудита 24.11:

  1. Нормализует `Brand.name` через `utils.brand_name.normalize_brand_name`:
     - кириллица → Title case (КОБОР → Кобор, гриль-мастер → Гриль-Мастер);
     - латинский капс без цифр → Title (KAYMAN → Kayman);
     - модельные коды с цифрами и смешанный регистр не трогаем (PSF 600 E).
  2. Мёрджит бренды, которые после нормализации получили **одинаковое**
     имя (case-insensitive): все товары переезжают на «главный» бренд
     (с бОльшим числом товаров, при равенстве — меньший id), остальные
     строки удаляются. Иначе после нормализации возникнут 2 строки с
     одним `name` и одинаковым lookup'ом.

По умолчанию — DRY-RUN (только показывает план). Реальные изменения —
с `--apply`. Всё в транзакции: либо всё, либо ничего.

Запуск (Render Shell или локально):
    cd pospro_new_server
    python -u -m scripts.normalize_brands                # dry-run
    python -u -m scripts.normalize_brands --apply        # применить
"""

import argparse
import os
import sys
from collections import defaultdict

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import func

from app import app
from extensions import db
from models.brand import Brand
from models.product import Product
from utils.brand_name import normalize_brand_name


def _count_products_by_brand() -> dict[int, int]:
    """Сколько товаров привязано к каждому бренду."""
    rows = db.session.query(
        Product.brand_id, func.count(Product.id)
    ).filter(Product.brand_id.isnot(None)).group_by(Product.brand_id).all()
    return {bid: cnt for bid, cnt in rows}


def _pick_target(ids: list[int], counts: dict[int, int]) -> int:
    """Главный бренд из группы дублей: максимум товаров → минимум id."""
    return sorted(ids, key=lambda i: (-counts.get(i, 0), i))[0]


def main(apply: bool) -> int:
    with app.app_context():
        brands = Brand.query.order_by(Brand.id).all()
        counts = _count_products_by_brand()
        total = len(brands)

        # Группируем по нормализованному имени (case-insensitive).
        groups: dict[str, list[Brand]] = defaultdict(list)
        for b in brands:
            key = normalize_brand_name(b.name).lower()
            groups[key].append(b)

        renames: list[tuple[Brand, str]] = []  # (brand, new_name) где name меняется
        merges: list[tuple[Brand, list[Brand]]] = []  # (target, [sources])

        for key, group in groups.items():
            normalized = normalize_brand_name(group[0].name)
            if len(group) == 1:
                b = group[0]
                if b.name != normalized:
                    renames.append((b, normalized))
                continue
            # Дубли после нормализации → мёрдж.
            ids = [g.id for g in group]
            target_id = _pick_target(ids, counts)
            target = next(g for g in group if g.id == target_id)
            sources = [g for g in group if g.id != target_id]
            merges.append((target, sources))
            # Target тоже может нуждаться в rename
            if target.name != normalized:
                renames.append((target, normalized))

        # --- Отчёт
        print(f'Всего брендов: {total}')
        print(f'Переименований: {len(renames)}')
        print(f'Групп для мёрджа: {len(merges)}')
        print()

        if renames:
            print('=== ПЕРЕИМЕНОВАНИЯ ===')
            for b, new_name in renames:
                print(f'  #{b.id:>5}  {b.name!r:40} -> {new_name!r}  ({counts.get(b.id, 0)} товаров)')
            print()

        if merges:
            print('=== МЁРДЖ ДУБЛЕЙ ===')
            for target, sources in merges:
                normalized = normalize_brand_name(target.name)
                total_products = counts.get(target.id, 0) + sum(counts.get(s.id, 0) for s in sources)
                print(f'  TARGET #{target.id} ({counts.get(target.id, 0)} тов.) <= {normalized!r}')
                for s in sources:
                    print(f'    + #{s.id:>5}  {s.name!r:40}  ({counts.get(s.id, 0)} товаров)')
                print(f'    = после мёрджа: {total_products} товаров')
            print()

        if not renames and not merges:
            print('Нечего менять — все бренды уже в канонической форме.')
            return 0

        if not apply:
            print('DRY-RUN. Для применения: python -m scripts.normalize_brands --apply')
            return 0

        # --- Применение в одной транзакции
        try:
            for target, sources in merges:
                for s in sources:
                    # Все товары source-бренда — на target.
                    db.session.execute(
                        Product.__table__.update()
                        .where(Product.brand_id == s.id)
                        .values(brand_id=target.id)
                    )
                    db.session.delete(s)

            for b, new_name in renames:
                b.name = new_name

            db.session.commit()
            print(f'OK. Применено: {len(renames)} переименований, '
                  f'смёрджено {sum(len(s) for _, s in merges)} бренд(ов) в {len(merges)} группах.')
            return 0
        except Exception as e:
            db.session.rollback()
            print(f'FAIL: {e}')
            return 1


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--apply', action='store_true', help='Применить изменения (по умолчанию dry-run)')
    args = p.parse_args()
    sys.exit(main(apply=args.apply))
