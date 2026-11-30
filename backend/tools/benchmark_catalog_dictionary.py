"""Run only on a disposable PostgreSQL instance. See the deployment runbook."""
import os
import resource
from concurrent.futures import ThreadPoolExecutor
from time import perf_counter

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.exc import ProgrammingError

from app.api.routes import router
from app.core.config import settings
from app.db.session import Base, SessionLocal, engine
from app.services.catalog import integration_filter_definitions
from app.services.catalog_dictionary import mark_dictionaries_dirty, refresh_dictionary

settings.internal_api_token = "local-benchmark-token"
headers = {"Authorization": "Bearer local-benchmark-token"}
api = FastAPI()
api.include_router(router, prefix="/api")
filters_path = "/api/integration/product-filters"
folders_path = "/api/filters/folders"
tree_path = "/api/integration/catalog-tree"

if os.environ.get("VR_DISPOSABLE_BENCHMARK_DATABASE") != "yes" or engine.dialect.name != "postgresql":
    raise SystemExit("Provide a disposable PostgreSQL database and VR_DISPOSABLE_BENCHMARK_DATABASE=yes")
with engine.connect() as connection:
    if connection.scalar(text("SELECT to_regclass('products')")):
        raise SystemExit("Refusing to seed a database that already contains products")


def timed(label, action):
    started = perf_counter()
    result = action()
    print(f"{label}: {perf_counter() - started:.3f}s", flush=True)
    return result


def seed():
    Base.metadata.create_all(engine)
    with engine.begin() as connection:
        connection.execute(text("""
            INSERT INTO products (id, code, name, section, brand, manufacturer, manager, country,
                                  material, color, quantity, search_text, created_at, updated_at)
            SELECT i, 'Код-' || i, 'Товар ' || i,
                   CASE WHEN i = 1 THEN ' БАНЯ ' WHEN i = 2 THEN 'БАНЯ' WHEN i = 3 THEN ''
                        ELSE 'Раздел ' || (i % 400) END,
                   'Бренд ' || (i % 900), 'Производитель ' || (i % 700), 'Менеджер ' || (i % 14),
                   'Страна ' || (i % 20), 'Материал ' || (i % 200), 'Цвет ' || (i % 125),
                   3, '', now(), now()
            FROM generate_series(1, 127771) i
        """))
        connection.execute(text("""
            INSERT INTO product_properties (product_id, name, value)
            SELECT i,
                   CASE j WHEN 1 THEN 'ПолныйПуть' WHEN 2 THEN 'Серийный номер'
                          WHEN 3 THEN 'Пустые значения' WHEN 4 THEN ''
                          ELSE 'Свойство ' || j END,
                   CASE j WHEN 1 THEN 'КАТАЛОГ|СЕКЦИЯ ' || (i % 300) || '|Товар ' || i
                          WHEN 2 THEN 'Уникальный ' || i
                          WHEN 3 THEN CASE i % 3 WHEN 0 THEN NULL WHEN 1 THEN ' ' ELSE '' END
                          ELSE CASE WHEN i % 173 = 0 THEN repeat('Ю', 450) || (i % 23)
                                    ELSE 'Значение ' || (i % (j * 19)) END END
            FROM generate_series(1, 127771) i CROSS JOIN generate_series(1, 32) j
        """))
        connection.execute(text("ANALYZE products"))
        connection.execute(text("ANALYZE product_properties"))


def refresh():
    with SessionLocal() as db:
        return refresh_dictionary(db)


def baseline():
    with SessionLocal() as db:
        return integration_filter_definitions(db)


timed("seed", seed)
with TestClient(api) as client:
    assert client.get(filters_path).status_code == 401
    assert timed("cold unprepared", lambda: client.get(filters_path, headers=headers)).status_code == 503
    definitions = timed("baseline filters (previous request-time SQL)", baseline)
    with SessionLocal() as db:
        try:
            db.execute(text("SELECT DISTINCT trim(section) FROM products ORDER BY lower(trim(section)), trim(section)"))
        except ProgrammingError as error:
            assert error.orig.sqlstate == "42P10"
            db.rollback()
        else:
            raise AssertionError("expected PostgreSQL to reject previous catalog tree SQL")
    assert timed("initial rebuild", refresh) == "refreshed"
    # Drop existing database connections and use a fresh HTTP app instance.
    engine.dispose()
    restarted_api = FastAPI()
    restarted_api.include_router(router, prefix="/api")
    with TestClient(restarted_api) as restarted_client:
        first = timed("first prepared HTTP filters", lambda: restarted_client.get(filters_path, headers=headers))
    assert first.status_code == 200 and first.json()["filters"] == definitions
    assert timed("repeat HTTP filters", lambda: client.get(filters_path, headers=headers)).status_code == 200
    tree = timed("catalog tree HTTP", lambda: client.get(tree_path, headers=headers)).json()
    assert sum(item["name"] == "БАНЯ" for item in tree) == 1
    assert not any(item["name"] != item["name"].strip() or not item["name"] for item in tree)
    with SessionLocal() as db:
        names = db.scalars(text("""
            SELECT name FROM (SELECT DISTINCT trim(section) AS name FROM products WHERE trim(section) <> '') s
            ORDER BY lower(name), name
        """)).all()
    assert [item["name"] for item in tree] == names
    assert all(item["name"] == item["code"] == item["id"] and item["parent_id"] is None
               and item["children"] == [] for item in tree)
    assert timed("folders HTTP", lambda: client.get(folders_path)).status_code == 200
    serial = next(item for item in definitions if item["key"] == "property:Серийный номер")
    assert len(serial["options"]) == 100 and serial["options_paginated"]
    options = timed("paginated property options HTTP", lambda: client.get(
        filters_path + "/property:Серийный номер/options", headers=headers,
        params={"page": 2, "page_size": 2},
    )).json()
    assert options["total"] == 127771 and options["items"] == serial["options"][2:4]

    def concurrent():
        with ThreadPoolExecutor(4) as threads:
            return list(threads.map(lambda _: client.get(filters_path, headers=headers).status_code, range(12)))

    assert timed("12 HTTP requests, concurrency=4", concurrent) == [200] * 12
    with SessionLocal() as db:
        db.execute(text("UPDATE product_properties SET value='Новый номер' WHERE product_id=1 AND name='Серийный номер'"))
        mark_dictionaries_dirty(db)
        db.rollback()
    assert refresh() == "fresh"
    with SessionLocal() as db:
        db.execute(text("UPDATE product_properties SET value='Новый номер' WHERE product_id=1 AND name='Серийный номер'"))
        db.execute(text("DELETE FROM products WHERE id=2"))
        mark_dictionaries_dirty(db)
        db.commit()
    assert client.get(filters_path, headers=headers).json() == first.json()
    assert timed("rebuild after committed catalog changes", refresh) == "refreshed"
    assert client.get(filters_path, headers=headers).json() != first.json()
    with engine.connect() as connection:
        sizes = connection.execute(text("""
            SELECT pg_relation_size('catalog_dictionary'), pg_total_relation_size('catalog_dictionary'),
                   temp_bytes FROM pg_stat_database WHERE datname = current_database()
        """)).one()
    print(f"snapshot_table_bytes={sizes[0]} snapshot_total_bytes={sizes[1]} pg_temp_bytes={sizes[2]}")
    print(f"app_peak_rss_mib={resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024:.1f}")
