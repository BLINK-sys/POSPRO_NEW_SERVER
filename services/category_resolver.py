"""
Резолвинг категорий из внешних поставщиков в наши канонич. категории.

Основная точка входа — `resolve_category_path(source, path)` — принимает
список имён от корня до листа (как приходит из воркера BIO/Equip) и
возвращает id листовой канонич. категории. Дерево создаётся при
необходимости; повторные вызовы с тем же path идут через таблицу
`category_alias` и мгновенно попадают в тот же id.

Алгоритм для каждого уровня (`_resolve_one`):
  1) `category_alias` (source, parent_id, LOWER(name)) → hit
  2) точное совпадение по `Category.name` (LOWER, тот же parent_id) →
     создаём alias `is_auto=true`, hit
  3) fuzzy-совпадение (SequenceMatcher ratio > 0.85) среди сиблингов
     под тем же parent_id → alias с `is_auto=true, needs_review=true`,
     hit (админ увидит в UI-фильтре «требует ревью» и подтвердит /
     переназначит)
  4) miss → создаём новую `Category` с нормализованным именем + alias
     `is_auto=true`

Все имена нормализуются через `utils.category_normalize.normalize_name`
(единая точка правды для регистра / аббревиатур).

Резолвер идемпотентен и потокобезопасен на уровне транзакции: коммит
делает вызывающий код (обычно endpoint создания товара). Внутри —
только `db.session.add()` / `db.session.flush()`, чтобы получить id
без коммита.
"""

from difflib import SequenceMatcher
from typing import Iterable, Optional

from sqlalchemy import func

from extensions import db
from models.category import Category
from models.category_alias import CategoryAlias
from utils.category_normalize import normalize_name


# Порог fuzzy-совпадения (0..1). Выше = строже. 0.85 подобрано эмпирически:
# «Пароконвектоматы» vs «Параконвектоматные аппараты» ≈ 0.75 — не тригерит
# автомерж (это правильно, разные семантически близкие имена лучше пусть
# админ смерджит вручную), а «Пароконвектоматы» vs «пароконвектомат» ≈
# 0.90 — тригерит (это опечатка/форма).
FUZZY_THRESHOLD = 0.85


def _slug_for_category(name: str) -> str:
    """
    Тонкая обёртка над существующим `safe_slugify` из routes/products.py —
    чтобы у категорий и товаров была одна и та же логика транслитерации.
    Импорт локальный, чтобы не тащить routes в services (циркулярная
    зависимость через blueprint).
    """
    from routes.products import safe_slugify
    return safe_slugify(name)


def _ensure_unique_slug(base: str) -> str:
    """Добавляет `-2`, `-3`, ... если base уже занят другой категорией."""
    if not base:
        return base
    candidate = base
    n = 2
    while Category.query.filter_by(slug=candidate).first() is not None:
        candidate = f'{base}-{n}'
        n += 1
    return candidate


def _find_alias(source: Optional[str], parent_id: Optional[int], name: str) -> Optional[CategoryAlias]:
    """Ищет alias case-insensitive по (source, parent_id, alias_name)."""
    q = CategoryAlias.query.filter(
        func.lower(CategoryAlias.alias_name) == name.lower()
    )
    q = q.filter(CategoryAlias.source.is_(None) if source is None else CategoryAlias.source == source)
    q = q.filter(CategoryAlias.parent_id.is_(None) if parent_id is None else CategoryAlias.parent_id == parent_id)
    return q.first()


def _find_alias_any_source(parent_id: Optional[int], name: str) -> Optional[CategoryAlias]:
    """
    Fallback-поиск alias БЕЗ учёта source — если один поставщик уже
    завёл эту категорию, второй поставщик с таким же именем пусть тоже
    попадает туда (не создаёт дубликат под другим source).
    """
    q = CategoryAlias.query.filter(
        func.lower(CategoryAlias.alias_name) == name.lower()
    )
    q = q.filter(CategoryAlias.parent_id.is_(None) if parent_id is None else CategoryAlias.parent_id == parent_id)
    return q.first()


def _find_category_exact(parent_id: Optional[int], name: str) -> Optional[Category]:
    """Точное совпадение по имени (case-insensitive) среди сиблингов."""
    q = Category.query.filter(func.lower(Category.name) == name.lower())
    q = q.filter(Category.parent_id.is_(None) if parent_id is None else Category.parent_id == parent_id)
    return q.first()


def _find_category_fuzzy(parent_id: Optional[int], name: str) -> Optional[Category]:
    """
    Fuzzy-поиск: SequenceMatcher.ratio() к каждой сиблинг-категории.
    Возвращаем лучшее совпадение выше FUZZY_THRESHOLD, иначе None.
    """
    q = Category.query
    q = q.filter(Category.parent_id.is_(None) if parent_id is None else Category.parent_id == parent_id)
    siblings = q.all()
    if not siblings:
        return None
    target = name.lower()
    best: Optional[Category] = None
    best_ratio = 0.0
    for cat in siblings:
        r = SequenceMatcher(None, cat.name.lower(), target).ratio()
        if r > best_ratio:
            best_ratio = r
            best = cat
    if best_ratio >= FUZZY_THRESHOLD:
        return best
    return None


def _create_category(parent_id: Optional[int], normalized_name: str) -> Category:
    """
    Создаёт новую Category с уникальным slug'ом. Не коммитит — только
    flush, чтобы получить id для дальнейшего создания alias'ов.
    """
    slug_base = _slug_for_category(normalized_name)
    slug = _ensure_unique_slug(slug_base)
    # Новая категория от синхронизации создаётся СКРЫТОЙ и с меткой is_new:
    # висит в табе «Новые категории», пока менеджер не сольёт её в
    # существующую или не примет. Товары в ней тоже скрыты (через
    # services/visibility — категория выключена).
    cat = Category(
        name=normalized_name,
        slug=slug,
        parent_id=parent_id,
        show_in_menu=False,
        is_new=True,
    )
    db.session.add(cat)
    db.session.flush()
    try:
        from services.visibility import invalidate_category_cache
        invalidate_category_cache()
    except Exception:
        pass
    return cat


def _create_alias(
    source: Optional[str],
    parent_id: Optional[int],
    alias_name: str,
    category_id: int,
    is_auto: bool = True,
    needs_review: bool = False,
) -> CategoryAlias:
    """
    Создаёт alias-запись. При race-condition (второй параллельный
    воркер уже создал такой же) db поймает UniqueConstraint и вызывающий
    поймает IntegrityError — на practice race редкая, workers сериализованы.
    """
    alias = CategoryAlias(
        source=source,
        parent_id=parent_id,
        alias_name=alias_name,
        category_id=category_id,
        is_auto=is_auto,
        needs_review=needs_review,
    )
    db.session.add(alias)
    db.session.flush()
    return alias


def _resolve_one(source: Optional[str], parent_id: Optional[int], raw_name: str) -> int:
    """
    Резолвит одно имя категории в id. См. docstring модуля — 4 шага
    fallback'а. Возвращает category_id.
    """
    name = (raw_name or '').strip()
    if not name:
        raise ValueError('resolve_category: пустое имя категории')

    # 1) alias с точным source
    alias = _find_alias(source, parent_id, name)
    if alias is not None:
        return alias.category_id

    # 1b) alias с любым source (в т.ч. вручную созданный админом или
    # seed при миграции существующих категорий) — чтобы не плодить
    # дубликаты для разных поставщиков.
    if source is not None:
        alias = _find_alias_any_source(parent_id, name)
        if alias is not None:
            # Регистрируем этот source тоже — в следующий раз найдём сразу
            # на шаге 1.
            _create_alias(source, parent_id, name, alias.category_id, is_auto=True)
            return alias.category_id

    # 2) точное совпадение по имени category (case-insensitive)
    normalized = normalize_name(name)
    cat = _find_category_exact(parent_id, normalized)
    if cat is not None:
        _create_alias(source, parent_id, name, cat.id, is_auto=True)
        return cat.id

    # 3) fuzzy среди сиблингов
    cat = _find_category_fuzzy(parent_id, normalized)
    if cat is not None:
        _create_alias(source, parent_id, name, cat.id, is_auto=True, needs_review=True)
        return cat.id

    # 4) miss → создаём новую
    new_cat = _create_category(parent_id, normalized)
    _create_alias(source, parent_id, name, new_cat.id, is_auto=True)
    return new_cat.id


def find_path_alias(source: Optional[str], path: Iterable[str]) -> Optional[int]:
    """category_id по полному пути поставщика (category_path_alias) или None."""
    if not source:
        return None
    from models.category_path_alias import CategoryPathAlias, make_path_key
    key = make_path_key(path)
    if not key:
        return None
    row = CategoryPathAlias.query.filter_by(source=source, path_key=key).first()
    return row.category_id if row is not None else None


def remember_path_alias(source: Optional[str], path: Iterable[str], category_id: int) -> None:
    """Запомнить «полный путь → категория» (upsert). Не коммитит."""
    if not source or not category_id:
        return
    from models.category_path_alias import CategoryPathAlias, make_path_key
    key = make_path_key(path)
    if not key:
        return
    row = CategoryPathAlias.query.filter_by(source=source, path_key=key).first()
    if row is None:
        db.session.add(CategoryPathAlias(source=source, path_key=key, category_id=category_id))
    elif row.category_id != category_id:
        row.category_id = category_id
    db.session.flush()


def repoint_path_aliases(source_ids: Iterable[int], target_id: int) -> int:
    """Слияние/удаление категорий: пути, ведущие в source_ids, → target_id."""
    from models.category_path_alias import CategoryPathAlias
    ids = [int(i) for i in source_ids if i]
    if not ids:
        return 0
    return CategoryPathAlias.query.filter(CategoryPathAlias.category_id.in_(ids)) \
        .update({CategoryPathAlias.category_id: target_id}, synchronize_session=False) or 0


def resolve_category_path(source: Optional[str], path: Iterable[str]) -> int:
    """
    Резолвит цепочку имён категорий от корня до листа в id листовой
    категории.

    1) Полный путь поставщика (category_path_alias) — устойчив к
       перестройке нашего дерева и различает одинаковые имена в разных
       ветках поставщика.
    2) Иначе — по уровням через `_resolve_one` с parent_id предыдущего
       уровня (category_alias / имя / fuzzy / новая скрытая категория).
       Результат запоминается как полный путь: следующий раз — шаг 1, а
       когда менеджер сольёт новую категорию в существующую, слияние
       перевесит путь и туда.

    Пример:
        resolve_category_path('bio', ['Оборудование', 'Тепловое', 'Пароконвектоматы'])

    Возвращает category_id последнего уровня. Не коммитит — вызывающий
    код (обычно create_product) сам делает db.session.commit().
    """
    names = [(n or '').strip() for n in path]
    names = [n for n in names if n]
    if not names:
        raise ValueError('resolve_category_path: пустой путь категории')

    hit = find_path_alias(source, names)
    if hit is not None:
        return hit

    parent_id: Optional[int] = None
    last_id: Optional[int] = None
    for name in names:
        last_id = _resolve_one(source, parent_id, name)
        parent_id = last_id
    remember_path_alias(source, names, last_id)
    return last_id


def preview_resolve_path(source: Optional[str], path: Iterable[str]) -> dict:
    """Пробный прогон resolve_category_path без записи в БД.

    Возвращает {'status': 'ok', 'category_id', 'fuzzy': bool} если весь путь
    ложится в существующие категории, или {'status': 'new', 'new_from': i,
    'parent_id'} — с какого уровня синхронизация создала бы новую (скрытую)
    ветку.
    """
    parent_id: Optional[int] = None
    fuzzy_hit = False
    names = [(n or '').strip() for n in path]
    names = [n for n in names if n]
    hit = find_path_alias(source, names)
    if hit is not None:
        return {'status': 'ok', 'category_id': hit, 'fuzzy': False, 'via': 'path'}
    for i, raw in enumerate(names):
        alias = _find_alias(source, parent_id, raw)
        if alias is None and source is not None:
            alias = _find_alias_any_source(parent_id, raw)
        if alias is not None:
            parent_id = alias.category_id
            continue
        normalized = normalize_name(raw)
        cat = _find_category_exact(parent_id, normalized)
        if cat is None:
            cat = _find_category_fuzzy(parent_id, normalized)
            if cat is not None:
                fuzzy_hit = True
        if cat is None:
            return {'status': 'new', 'new_from': i, 'parent_id': parent_id}
        parent_id = cat.id
    return {'status': 'ok', 'category_id': parent_id, 'fuzzy': fuzzy_hit}
