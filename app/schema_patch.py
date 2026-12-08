"""Идемпотентное самовыравнивание схемы для тестового режима.
1) Добавляет недостающие колонки.
2) Проверяет фактические типы существующих колонок и конвертирует при несовпадении
   (ADD COLUMN IF NOT EXISTS проверяет существование, но НЕ тип).
3) Заполняет NULL значениями по умолчанию и проставляет DEFAULT/NOT NULL.
"""
from sqlalchemy import text
from .database import engine

# col: (ожидаемый data_type из information_schema, DDL-тип, USING-выражение, DEFAULT)
_COLUMNS = {
    "family":       ("character varying", "VARCHAR(40)",  "left(family::text, 40)",    "'WinCut'"),
    "sort_order":   ("integer",           "INTEGER",      "sort_order::integer",       "100"),
    "release_year": ("character varying", "VARCHAR(20)",  "release_year::text",        "''"),
    "machines":     ("character varying", "VARCHAR(255)", "left(machines::text, 255)", "''"),
}

def ensure_schema() -> None:
    with engine.begin() as conn:
        for col, (want, ddl, using, default) in _COLUMNS.items():
            row = conn.execute(text(
                "SELECT data_type, is_nullable FROM information_schema.columns "
                "WHERE table_schema = 'public' AND table_name = 'software_versions' "
                "AND column_name = :c"), {"c": col}).first()
            if row is None:
                # колонки нет — создаём сразу правильного типа
                conn.execute(text(
                    f"ALTER TABLE software_versions ADD COLUMN {col} {ddl} NOT NULL DEFAULT {default}"))
                continue
            actual, nullable = row
            if actual != want:
                # колонка есть, но тип не тот (ваш случай: release_year INTEGER) — конвертируем
                conn.execute(text(
                    f"ALTER TABLE software_versions ALTER COLUMN {col} TYPE {ddl} USING {using}"))
            # NULL → значение по умолчанию
            conn.execute(text(
                f"UPDATE software_versions SET {col} = {default} WHERE {col} IS NULL"))
            if nullable == "YES":
                conn.execute(text(
                    f"ALTER TABLE software_versions ALTER COLUMN {col} SET DEFAULT {default}"))
                conn.execute(text(
                    f"ALTER TABLE software_versions ALTER COLUMN {col} SET NOT NULL"))
        # наследие INTEGER-колонки: год 0 → пустая строка
        conn.execute(text(
            "UPDATE software_versions SET release_year = '' WHERE release_year = '0'"))
