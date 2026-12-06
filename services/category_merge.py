"""Перенос всего, что ссылается на категорию, в другую категорию.

Общая часть слияния категорий: ручное слияние в админке
(routes/category_aliases.py), слияние новых веток и перестройка дерева
(scripts/apply_new_tree.py). Удаление самой категории и редирект её адреса
делает вызывающий код.

Что ссылается на category.id и куда уходит:
  product.category_id                  → target
  category.parent_id (дети)            → target
  category_alias (category_id/parent)  → target (без нарушения UNIQUE)
  category_path_alias                  → target
  header_menu_items                    → target (пункты шапки)
  homepage_categories                  → target
  homepage_block_items (блоки-категории главной) → target, без дублей в блоке
  search_page_categories (UNIQUE category_id)    → target или удалить дубль
  section_card_categories (UNIQUE card+category) → target или удалить дубль
customer_activity_events.category_id — история, на удалении SET NULL, не трогаем.
"""
from __future__ import annotations

from typing import Iterable

from sqlalchemy import text

from extensions import db
from models.category_alias import CategoryAlias


def relink_aliases_into(target_id: int, source_ids: set[int]) -> int:
    """Алиасы источников → target, не нарушая UNIQUE(source, parent, name).
    При конфликте имени под target лишний алиас удаляется (путь поставщика
    при этом сохраняется в category_path_alias)."""
    existing = {(a.source, a.parent_id, (a.alias_name or '').lower())
                for a in CategoryAlias.query.filter(CategoryAlias.parent_id == target_id).all()}
    moved = 0
    rows = CategoryAlias.query.filter(
        (CategoryAlias.category_id.in_(source_ids)) | (CategoryAlias.parent_id.in_(source_ids))
    ).all()
    for a in rows:
        if a.category_id in source_ids:
            a.category_id = target_id
        if a.parent_id in source_ids:
            key = (a.source, target_id, (a.alias_name or '').lower())
            if key in existing:
                db.session.delete(a)
                continue
            a.parent_id = target_id
            existing.add(key)
        moved += 1
    db.session.flush()
    return moved


def _repoint_unique(table: str, scope_col: str | None, ids: list[int], target_id: int) -> None:
    """UPDATE category_id, а где получился бы дубль — удалить строку источника.
    scope_col — колонка, в пределах которой category_id уникален (None — глобально)."""
    if scope_col is None:
        has_target = db.session.execute(
            text(f'SELECT 1 FROM {table} WHERE category_id = :t LIMIT 1'), {'t': target_id}).first()
        if has_target:
            db.session.execute(text(f'DELETE FROM {table} WHERE category_id = ANY(:ids)'), {'ids': ids})
        else:
            # Источников может быть несколько — оставляем одну строку
            keep = db.session.execute(
                text(f'SELECT id FROM {table} WHERE category_id = ANY(:ids) ORDER BY id LIMIT 1'),
                {'ids': ids}).scalar()
            if keep is not None:
                db.session.execute(text(f'DELETE FROM {table} WHERE category_id = ANY(:ids) AND id <> :k'),
                                   {'ids': ids, 'k': keep})
                db.session.execute(text(f'UPDATE {table} SET category_id = :t WHERE id = :k'),
                                   {'t': target_id, 'k': keep})
        return
    db.session.execute(text(f"""
        DELETE FROM {table} s
        WHERE s.category_id = ANY(:ids)
          AND (EXISTS (SELECT 1 FROM {table} t WHERE t.{scope_col} = s.{scope_col} AND t.category_id = :t)
               OR EXISTS (SELECT 1 FROM {table} o WHERE o.{scope_col} = s.{scope_col}
                          AND o.category_id = ANY(:ids) AND o.id < s.id))
    """), {'ids': ids, 't': target_id})
    db.session.execute(text(f'UPDATE {table} SET category_id = :t WHERE category_id = ANY(:ids)'),
                       {'ids': ids, 't': target_id})


def move_category_refs(source_ids: Iterable[int], target_id: int, *, move_children: bool = True) -> dict:
    """Перевесить всё с source_ids на target_id. Категории не удаляет."""
    ids = sorted({int(i) for i in source_ids if i and int(i) != int(target_id)})
    if not ids:
        return {'products_moved': 0, 'aliases_relinked': 0}
    t = int(target_id)
    products_moved = db.session.execute(
        text('UPDATE product SET category_id = :t WHERE category_id = ANY(:ids)'),
        {'t': t, 'ids': ids}).rowcount or 0
    aliases = relink_aliases_into(t, set(ids))
    from services.category_resolver import repoint_path_aliases
    repoint_path_aliases(ids, t)
    if move_children:
        db.session.execute(
            text('UPDATE category SET parent_id = :t WHERE parent_id = ANY(:ids) AND NOT (id = ANY(:ids))'),
            {'t': t, 'ids': ids})
    db.session.execute(text('UPDATE header_menu_items SET category_id = :t WHERE category_id = ANY(:ids)'),
                       {'t': t, 'ids': ids})
    db.session.execute(text('UPDATE homepage_categories SET category_id = :t WHERE category_id = ANY(:ids)'),
                       {'t': t, 'ids': ids})
    # Блоки-категории главной: item_id = id категории
    db.session.execute(text("""
        DELETE FROM homepage_block_items s
        USING homepage_blocks b
        WHERE s.block_id = b.id AND b.type IN ('category', 'categories')
          AND s.item_id = ANY(:ids)
          AND (EXISTS (SELECT 1 FROM homepage_block_items t WHERE t.block_id = s.block_id AND t.item_id = :t)
               OR EXISTS (SELECT 1 FROM homepage_block_items o WHERE o.block_id = s.block_id
                          AND o.item_id = ANY(:ids) AND o.id < s.id))
    """), {'ids': ids, 't': t})
    db.session.execute(text("""
        UPDATE homepage_block_items s SET item_id = :t
        FROM homepage_blocks b
        WHERE s.block_id = b.id AND b.type IN ('category', 'categories') AND s.item_id = ANY(:ids)
    """), {'ids': ids, 't': t})
    _repoint_unique('search_page_categories', None, ids, t)
    _repoint_unique('section_card_categories', 'section_card_id', ids, t)
    db.session.flush()
    return {'products_moved': products_moved, 'aliases_relinked': aliases}
