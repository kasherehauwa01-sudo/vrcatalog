"""Durable catalog dictionaries, rebuilt outside HTTP request threads."""
import logging
from datetime import datetime, timedelta, timezone
from threading import Thread
from time import perf_counter, sleep

from sqlalchemy import select, text, update
from sqlalchemy.dialects.postgresql import insert

from app.db.session import SessionLocal
from app.models.catalog import CatalogDictionary

logger = logging.getLogger(__name__)
FRESH_FOR = timedelta(minutes=30)
STALE_FOR = timedelta(minutes=10)
LOCK_KEY = 7242041


class DictionaryUnavailable(Exception):
    pass


def now_utc():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def mark_dictionaries_dirty(db):
    """Call in the transaction that changes the catalog."""
    if db.get_bind().dialect.name == "postgresql":
        now = now_utc()
        table = CatalogDictionary.__table__
        db.execute(insert(table).values(id=1, dirty_since=now).on_conflict_do_update(
            index_elements=[table.c.id],
            set_={"revision": table.c.revision + 1,
                  "dirty_since": text("coalesce(catalog_dictionary.dirty_since, excluded.dirty_since)")},
        ))


def read_dictionary(db, key, builder):
    if db.get_bind().dialect.name != "postgresql":
        return builder(db), "live"
    table = CatalogDictionary.__table__
    row = db.execute(select(table.c.built_at, table.c.dirty_since, table.c[key]).where(table.c.id == 1)).first()
    if not row or row.built_at is None or row[2] is None:
        raise DictionaryUnavailable("cold")
    now = now_utc()
    if row.dirty_since is None and now < row.built_at + FRESH_FOR:
        return row[2], "fresh"
    stale_since = min(row.dirty_since or now, row.built_at + FRESH_FOR)
    if now >= stale_since + STALE_FOR:
        raise DictionaryUnavailable("stale_expired")
    return row[2], "stale"


def refresh_dictionary(db):
    from app.services.catalog import folder_paths, integration_filter_definitions

    started = perf_counter()
    if db.get_bind().dialect.name != "postgresql":
        return "unsupported"
    try:
        db.connection(execution_options={"isolation_level": "REPEATABLE READ"})
        if not db.scalar(text("SELECT pg_try_advisory_xact_lock(:key)"), {"key": LOCK_KEY}):
            db.rollback()
            return "busy"
        table = CatalogDictionary.__table__
        row = db.execute(select(table.c.built_at, table.c.dirty_since).where(table.c.id == 1)).first()
        if row and row.dirty_since is None and row.built_at and now_utc() < row.built_at + FRESH_FOR:
            db.rollback()
            return "fresh"

        # Bound each rebuild's resource use; HTTP queries retain their settings.
        db.execute(text("SET LOCAL work_mem = '8MB'"))
        db.execute(text("SET LOCAL max_parallel_workers_per_gather = 0"))
        db.execute(text("SET LOCAL statement_timeout = '90s'"))
        db.execute(text("SET LOCAL lock_timeout = '2s'"))
        filters = integration_filter_definitions(db)
        folders = folder_paths(db)
        values = dict(filters=filters, folders=folders, built_at=now_utc(), dirty_since=None)
        if row is None:
            db.execute(insert(table).values(id=1, **values))
        else:
            # If a catalog update committed during this snapshot, PostgreSQL
            # raises a serialization failure instead of clearing its dirty marker.
            db.execute(update(table).where(table.c.id == 1).values(**values))
        db.commit()
        logger.info("catalog_dictionary refresh=ok elapsed_ms=%.1f", (perf_counter() - started) * 1000)
        return "refreshed"
    except Exception as error:
        db.rollback()
        logger.warning("catalog_dictionary refresh=failed error=%s elapsed_ms=%.1f",
                       type(error).__name__, (perf_counter() - started) * 1000)
        raise


def start_dictionary_worker():
    def run():
        while True:
            try:
                with SessionLocal() as db:
                    if refresh_dictionary(db) == "unsupported":
                        return
            except Exception:
                sleep(30)
            else:
                sleep(15)
    Thread(target=run, name="catalog-dictionary", daemon=True).start()


if __name__ == "__main__":
    with SessionLocal() as session:
        print(refresh_dictionary(session))
