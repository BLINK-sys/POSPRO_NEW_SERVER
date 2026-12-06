"""
Новое дерево категорий (SEO-ТЗ 24.11, этап 3, CRM #4467 п.193–199).

Данные аудитора — scripts/data/new_tree_2026_11/:
  transfer.csv  — «2 Таблица переноса категорий»: ID, действие, «Куда 301»
  new_tree.md   — «3 Новые категории»: 14 разделов, ID основы или «создать»

Что делает (одна транзакция):
  1. Создаёт категории «создать» (4 шт).
  2. ОСНОВА: переименовать и переставить по new_tree.md, ID и адрес те же,
     порядок — как в файле (первым «POS и автоматизация»), включить.
  3. «Перенести товары» / «Пустая» / «Запчасти» + решения по категориям вне
     таблицы (EXTRA) и «Решить вручную» (MANUAL): от самых глубоких к корню —
     всё, что ссылается на категорию (товары, алиасы, полные пути поставщиков,
     шапка, главная, разделы), → целевая категория; старый адрес → 301
     (reason=new_tree, без цепочек); категория удаляется.
  4. «Удалить, 301 на /»: товары без категории (они и так скрыты), адрес → /.
  5. Пересчёт видимости товаров, сброс кэшей.

Товары из стоп-листа в «Запчастях» уже скрыты правилами воркеров (этап 1) —
переносятся скрытыми; расходники переносятся видимыми.

ПЕРЕД --apply: снимок базы (Render → Postgres → Backups) и заполненные
полные пути поставщиков (POST /api/admin/categories/path-aliases/seed для bio
и equip), иначе связи выгрузок с удалёнными категориями пропадут.

Запуск:
    cd pospro_new_server
    python -u -m scripts.apply_new_tree                 # сухой прогон, отчёт
    python -u -m scripts.apply_new_tree --apply         # применить
Откат — только восстановлением снимка базы.
"""
import argparse
import csv
import json
import os
import re
import sys
from collections import Counter, defaultdict

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import text  # noqa: E402

from app import app  # noqa: E402
from extensions import db  # noqa: E402
from models.category import Category  # noqa: E402

DATA = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'data', 'new_tree_2026_11')

ACT_BASE = 'ОСНОВА'
ACT_MOVE = 'Перенести товары, 301'
ACT_EMPTY = 'Пустая: удалить, 301'
ACT_PARTS = 'Запчасти'
ACT_HOME = 'Удалить, 301 на /'
ACT_MANUAL = 'Решить вручную'

# Категории, созданные после 25.11 (их нет в таблице аудитора): куда слить.
EXTRA = {
    3460: 770,   # Нейтральное > Ванны моповые            → Ванны моечные
    3461: 770,   # Нейтральное > Ванны для обработки яиц  → Ванны моечные
    3462: 770,   # Нейтральное > Ванны моечные цельнотянутые → Ванны моечные
    3473: 842,   # Посудомоечное > Машины стаканомоечные  → Стаканомоечные машины
    3472: 834,   # Посудомоечное > Машины котломоечные    → Котломоечные машины
    3471: 1572,  # Кофейное > Бойлеры                     → Кипятильники и водонагреватели
    3470: 814,   # Холодильное > Шкафы холодильные универсальные → Шкафы холодильные и морозильные
}
# «Решить вручную» (2 строки): решение принято при переносе.
MANUAL_MERGE = {2134: 881}   # Аксессуары > Аксессуары (1 товар — заглушка овощерезки) → Аксессуары для электромеханического
MANUAL_HOME = {2117}         # Аксессуары (корень, пустой) → /
# Редиректы Битрикса, которые уже до переноса вели на несуществующие
# категории (404 на проде) → живая категория нового дерева.
FIX_BITRIX = {
    '/catalog/oborudovanie_dlya_avtomatizatsii/kartochnyy_printer/': 657,  # → POS и автоматизация
    '/catalog/osnovnoe/marinator/': 1598,                                  # → Для мясного цеха
}


def slug_from_url(u: str):
    m = re.search(r'/category/([^/?#]+)/?', u or '')
    return m.group(1) if m else None


def load_transfer():
    with open(os.path.join(DATA, 'transfer.csv'), encoding='utf-8-sig') as f:
        return list(csv.DictReader(f))


def load_new_tree():
    """[(path_list, base_id | None)] в порядке файла."""
    out = []
    for line in open(os.path.join(DATA, 'new_tree.md'), encoding='utf-8'):
        if not line.startswith('|') or line.startswith('| Новая категория') or line.startswith('|---'):
            continue
        cells = [c.strip() for c in line.strip().strip('|').split('|')]
        if len(cells) < 3:
            continue
        path = [p.strip() for p in cells[0].split('>')]
        base = None if cells[2] == 'создать' else int(cells[2])
        out.append((path, base))
    return out


def action_of(row):
    a = row['Действие']
    for key in (ACT_BASE, ACT_MOVE, ACT_EMPTY, ACT_PARTS, ACT_HOME, ACT_MANUAL):
        if a.startswith(key):
            return key
    raise ValueError(f'Неизвестное действие: {a!r} (ID {row["ID"]})')


def build_plan():
    cats = {c.id: c for c in Category.query.all()}
    by_slug = {c.slug: c.id for c in cats.values()}
    parent0 = {cid: c.parent_id for cid, c in cats.items()}

    def depth(cid):
        d, cur, guard = 0, cid, 0
        while cur is not None and guard < 64:
            cur = parent0.get(cur)
            d += 1
            guard += 1
        return d

    rows = load_transfer()
    tree = load_new_tree()
    errors = []
    row_by_id = {int(r['ID']): r for r in rows}

    base_ids_csv = {int(r['ID']) for r in rows if action_of(r) == ACT_BASE}
    base_ids_tree = {b for _, b in tree if b is not None}
    if base_ids_csv != base_ids_tree:
        errors.append(f'ОСНОВА в таблице и в дереве расходятся: '
                      f'{sorted(base_ids_csv ^ base_ids_tree)[:20]}')

    merges = []   # (src, tgt, kind)
    homes = []    # (src, kind)
    for r in rows:
        cid = int(r['ID'])
        act = action_of(r)
        if cid not in cats:
            errors.append(f'Категории {cid} нет в базе')
            continue
        if act in (ACT_MOVE, ACT_EMPTY, ACT_PARTS):
            tslug = slug_from_url(r['Куда 301 / перенос'])
            tid = by_slug.get(tslug)
            if tid is None:
                errors.append(f'{cid}: цель {r["Куда 301 / перенос"]} не найдена')
                continue
            if tid not in base_ids_tree:
                errors.append(f'{cid}: цель {tid} не ОСНОВА')
            merges.append((cid, tid, act))
        elif act == ACT_HOME:
            homes.append((cid, act))
        elif act == ACT_MANUAL:
            if cid in MANUAL_MERGE:
                merges.append((cid, MANUAL_MERGE[cid], 'Решить вручную → слить'))
            elif cid in MANUAL_HOME:
                homes.append((cid, 'Решить вручную → на главную'))
            else:
                errors.append(f'{cid}: «Решить вручную» без решения')
    for cid, tid in EXTRA.items():
        if cid in cats and cid not in row_by_id:
            merges.append((cid, tid, 'Вне таблицы → слить'))
    unknown = [cid for cid in cats if cid not in row_by_id and cid not in EXTRA]
    for cid in unknown:
        c = cats[cid]
        if not c.is_new:
            errors.append(f'Категория {cid} «{c.name}» вне таблицы и без решения')

    merges.sort(key=lambda m: -depth(m[0]))
    homes.sort(key=lambda h: -depth(h[0]))
    return {'cats': cats, 'tree': tree, 'merges': merges, 'homes': homes,
            'errors': errors, 'unknown_new': [u for u in unknown if cats[u].is_new]}


def apply_tree(tree, report):
    """Шаги 1–2: создать новые, переставить основы. → {path_key: id}"""
    from routes.categories import ensure_unique_category_slug
    from routes.products import safe_slugify
    ids = {}
    order_in_parent = Counter()
    for path, base in tree:
        key = ' > '.join(path)
        parent_key = ' > '.join(path[:-1]) if len(path) > 1 else None
        parent_id = ids.get(parent_key) if parent_key else None
        if parent_key and parent_id is None:
            raise RuntimeError(f'Нет родителя для «{key}»')
        name = path[-1]
        order = order_in_parent[parent_key]
        order_in_parent[parent_key] += 1
        if base is None:
            cat = Category(name=name, slug=ensure_unique_category_slug(safe_slugify(name)),
                           parent_id=parent_id, order=order, show_in_menu=True, is_new=False)
            db.session.add(cat)
            db.session.flush()
            report['created'].append({'id': cat.id, 'path': key, 'slug': cat.slug})
        else:
            cat = db.session.get(Category, base)
            changes = {}
            if cat.name != name:
                changes['name'] = [cat.name, name]
                cat.name = name
            if cat.parent_id != parent_id:
                changes['parent_id'] = [cat.parent_id, parent_id]
                cat.parent_id = parent_id
            if not cat.show_in_menu or cat.is_new:
                changes['shown'] = True
                cat.show_in_menu = True
                cat.is_new = False
            cat.order = order
            if changes:
                report['bases_changed'].append({'id': base, 'path': key, **changes})
        ids[key] = cat.id
    db.session.flush()
    return ids


def merge_one(src_id, tgt_id, report, kind):
    from services.category_merge import move_category_refs
    from services.redirects import category_path, redirect_categories
    src = db.session.get(Category, src_id)
    tgt = db.session.get(Category, tgt_id)
    if src is None or tgt is None:
        report['skipped'].append({'id': src_id, 'why': 'нет категории'})
        return
    if not tgt.image_url and src.image_url:
        tgt.image_url = src.image_url
    refs = move_category_refs([src_id], tgt_id)
    redirect_categories([src.slug], category_path(tgt.slug), 'new_tree')
    db.session.execute(text('DELETE FROM category WHERE id = :i'), {'i': src_id})
    report['merged'][kind] += 1
    report['products_moved'][kind] += refs['products_moved']
    report['aliases_relinked'] += refs['aliases_relinked']


def home_one(src_id, report, kind):
    from services.redirects import redirect_categories
    src = db.session.get(Category, src_id)
    if src is None:
        return
    n = db.session.execute(text('UPDATE product SET category_id = NULL WHERE category_id = :i'),
                           {'i': src_id}).rowcount or 0
    db.session.execute(text('UPDATE category SET parent_id = NULL WHERE parent_id = :i'), {'i': src_id})
    db.session.execute(text('DELETE FROM homepage_categories WHERE category_id = :i'), {'i': src_id})
    db.session.execute(text("""DELETE FROM homepage_block_items s USING homepage_blocks b
        WHERE s.block_id = b.id AND b.type IN ('category','categories') AND s.item_id = :i"""), {'i': src_id})
    redirect_categories([src.slug], '/', 'new_tree')
    db.session.execute(text('DELETE FROM category WHERE id = :i'), {'i': src_id})
    report['merged'][kind] += 1
    report['products_uncategorized'] += n


def rebuild_header(report):
    """П.202: верхняя полоса шапки = 14 разделов в порядке файла 3 (первым
    POS). Старые пункты выключаются, не удаляются — вернуть можно в админке
    (Шапка → Разделы категорий)."""
    from models.header_settings import HeaderMenuItem
    old = HeaderMenuItem.query.filter(HeaderMenuItem.parent_id.is_(None),
                                      HeaderMenuItem.is_active.is_(True)).all()
    for it in old:
        it.is_active = False
    roots = Category.query.filter(Category.parent_id.is_(None), Category.is_new.is_(False))         .order_by(Category.order).all()
    for i, c in enumerate(roots):
        db.session.add(HeaderMenuItem(kind='category', category_id=c.id, order=i, is_active=True,
                                      has_children_mode=False, border_enabled=False))
    db.session.flush()
    report['header'] = {'disabled_old': [it.id for it in old], 'new_items': [c.name for c in roots]}


def fix_bitrix(report):
    from models.url_redirect import UrlRedirect
    from services.redirects import category_path, upsert_redirect
    for src, cid in FIX_BITRIX.items():
        row = UrlRedirect.query.filter_by(source=src).first()
        cat = db.session.get(Category, cid)
        if row is None or cat is None:
            continue
        upsert_redirect(src, category_path(cat.slug), 301, row.reason or 'bitrix')
        report['bitrix_fixed'].append([src, category_path(cat.slug)])


def final_stats():
    rows = db.session.query(Category.id, Category.parent_id, Category.name, Category.is_new).all()
    parent = {r.id: r.parent_id for r in rows}
    def depth(cid):
        d, cur = 0, cid
        while cur is not None and d < 64:
            cur = parent.get(cur)
            d += 1
        return d
    roots = [(r.id, r.name, r.is_new) for r in rows if r.parent_id is None]
    deep = [(r.id, r.name, depth(r.id)) for r in rows if depth(r.id) > 3]
    return {'categories_total': len(rows), 'roots': roots, 'deeper_than_3': deep}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--apply', action='store_true', help='применить (иначе сухой прогон)')
    ap.add_argument('--report', default='new_tree_report.json')
    args = ap.parse_args()

    with app.app_context():
        plan = build_plan()
        if plan['errors']:
            print('ОШИБКИ ПЛАНА:')
            for e in plan['errors']:
                print('  ', e)
            sys.exit(1)
        report = {'apply': args.apply,
                  'created': [], 'bases_changed': [], 'merged': Counter(),
                  'products_moved': Counter(), 'aliases_relinked': 0,
                  'products_uncategorized': 0, 'skipped': [], 'bitrix_fixed': [],
                  'unknown_new_left': plan['unknown_new']}
        try:
            apply_tree(plan['tree'], report)
            for src, tgt, kind in plan['merges']:
                merge_one(src, tgt, report, kind)
            for src, kind in plan['homes']:
                home_one(src, report, kind)
            fix_bitrix(report)
            rebuild_header(report)
            from services.visibility import recompute_products_sql, invalidate_category_cache
            invalidate_category_cache()
            report['products_recomputed'] = recompute_products_sql(None)
            report['final'] = final_stats()
            if args.apply:
                db.session.commit()
            else:
                db.session.rollback()
        except Exception:
            db.session.rollback()
            raise
        if args.apply:
            from services.redirects import invalidate_map_cache
            invalidate_map_cache()
        out = {k: (dict(v) if isinstance(v, Counter) else v) for k, v in report.items()}
        with open(args.report, 'w', encoding='utf-8') as f:
            json.dump(out, f, ensure_ascii=False, indent=1, default=str)
        print(json.dumps({k: out[k] for k in ('apply', 'merged', 'products_moved', 'aliases_relinked',
                                             'products_uncategorized', 'products_recomputed')},
                         ensure_ascii=False, indent=1))
        print('создано:', len(out['created']), '| основ изменено:', len(out['bases_changed']),
              '| категорий итого:', out['final']['categories_total'],
              '| корней:', len(out['final']['roots']), '| глубже 3:', len(out['final']['deeper_than_3']))
        print('отчёт:', args.report, '| ПРИМЕНЕНО' if args.apply else '| СУХОЙ ПРОГОН — откат')


if __name__ == '__main__':
    main()
