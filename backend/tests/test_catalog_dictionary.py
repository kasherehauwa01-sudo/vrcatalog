import os
import runpy
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.api import device_access, routes
from app.core.config import settings
from app.db.session import Base, get_db
from app.importer.xml_importer import XMLCatalogImporter
from app.services import catalog_dictionary as dictionary


class DirectoryFailureTests(unittest.TestCase):
    def test_database_failure_is_a_sanitized_503(self):
        with patch.object(routes, "read_dictionary", side_effect=OperationalError(
            "internal sensitive details", {}, RuntimeError("connection failed"),
        )), patch.object(settings, "internal_api_token", "test-token"), self.assertLogs(routes.logger) as logs:
            app = FastAPI()
            app.include_router(routes.router)
            with TestClient(app) as client:
                response = client.get("/integration/product-filters", headers={"Authorization": "Bearer test-token"})
            self.assertEqual(response.status_code, 503)
            self.assertEqual(response.headers["Retry-After"], "30")
            self.assertIn("cache=unavailable", logs.output[0])
            self.assertNotIn("sensitive", response.text + str(logs.output))
            self.assertNotIn("test-token", response.text + str(logs.output))

    def test_proxy_secret_and_bearer_are_both_required_for_service_folders(self):
        app = FastAPI()
        app.include_router(device_access.proxy_router)
        with patch.object(settings, "internal_api_token", "test-token"), \
             patch.object(settings, "device_proxy_secret", "temporary-test-proxy-secret"), TestClient(app) as client:
            auth = {"Authorization": "Bearer test-token"}
            proof = {"X-VR-Device-Secret": settings.device_proxy_secret}
            self.assertEqual(client.get("/access/verify-folders", headers=auth).status_code, 403)
            self.assertEqual(client.get("/access/verify-folders", headers=proof).status_code, 403)
            self.assertEqual(client.get("/access/verify-folders", headers={**auth, **proof}).status_code, 204)
            self.assertEqual(client.get("/access/verify", headers={**auth, **proof}).status_code, 403)


@unittest.skipUnless(os.environ.get("VR_TEST_POSTGRES_URL"), "Requires a disposable PostgreSQL instance")
class DictionaryPostgresTests(unittest.TestCase):
    def setUp(self):
        url = os.environ["VR_TEST_POSTGRES_URL"]
        default = create_engine(url)
        self.addCleanup(default.dispose)
        schema = f"test_catalog_dictionary_{uuid4().hex}"
        with default.begin() as connection:
            connection.execute(text(f"CREATE SCHEMA {schema}"))

        def drop_schema():
            with default.begin() as connection:
                connection.execute(text(f"DROP SCHEMA {schema} CASCADE"))

        self.addCleanup(drop_schema)
        self.engine = create_engine(url, connect_args={"options": f"-c search_path={schema}"})
        self.addCleanup(self.engine.dispose)
        Base.metadata.create_all(self.engine)
        app = FastAPI()
        app.include_router(routes.router)

        def get_test_db():
            with Session(self.engine) as db:
                yield db

        app.dependency_overrides[get_db] = get_test_db
        self.client = self.enterContext(TestClient(app))
        self.enterContext(patch.object(settings, "internal_api_token", "local-test-token"))
        self.headers = {"Authorization": "Bearer local-test-token"}
        self.path = "/integration/product-filters"

    def import_xml(self, content):
        with tempfile.TemporaryDirectory() as directory, Session(self.engine, autoflush=False) as db:
            file = Path(directory) / "products.xml"
            file.write_text(content, encoding="utf-8")
            XMLCatalogImporter().import_file(db, file, file.name)

    def refresh(self):
        with Session(self.engine) as db:
            return dictionary.refresh_dictionary(db)

    def test_migration_upgrade_and_downgrade(self):
        path = Path(__file__).resolve().parents[1] / "alembic/versions/0031_catalog_dictionary.py"
        migration = runpy.run_path(str(path))
        with self.engine.begin() as connection, Operations.context(MigrationContext.configure(connection)):
            migration["downgrade"]()
            self.assertFalse(inspect(connection).has_table("catalog_dictionary"))
            self.assertTrue(inspect(connection).has_table("products"))
            migration["upgrade"]()
            columns = {column["name"] for column in inspect(connection).get_columns("catalog_dictionary")}
            self.assertEqual(columns, {"id", "revision", "dirty_since", "built_at", "filters", "folders"})
        self.assertEqual(self.refresh(), "refreshed")

    def test_import_failure_staleness_recovery_and_deletion(self):
        self.assertEqual(self.client.get(self.path, headers=self.headers).status_code, 503)
        self.import_xml("<Товары><Товар><Код>1</Код><Название>Товар</Название><Раздел> БАНЯ </Раздел></Товар></Товары>")
        self.assertEqual(self.refresh(), "refreshed")
        old = self.client.get(self.path, headers=self.headers).json()
        self.assertEqual(old["filters"][0]["options"][0]["value"], "БАНЯ")
        tree = self.client.get("/integration/catalog-tree", headers=self.headers)
        self.assertEqual(tree.json(), [{"id": "БАНЯ", "code": "БАНЯ", "name": "БАНЯ", "parent_id": None, "children": []}])
        with self.assertRaises(ValueError):
            self.import_xml("<Товары><Товар><Код>1</Код><Название>Товар</Название><Раздел>ОТКАТ</Раздел></Товар><Товар><Код>2</Код></Товар></Товары>")
        self.assertEqual(self.refresh(), "fresh")
        self.import_xml("<Товары><Товар><Код>1</Код><Название>Товар</Название><Раздел>ПОСУДА</Раздел></Товар></Товары>")
        self.assertEqual(self.client.get(self.path, headers=self.headers).json(), old)
        with Session(self.engine) as db:
            db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": dictionary.LOCK_KEY})
            self.assertEqual(self.refresh(), "busy")
        with patch("app.services.catalog.integration_filter_definitions", side_effect=RuntimeError("rebuild failure")):
            with self.assertRaises(RuntimeError):
                self.refresh()
        self.assertEqual(self.client.get(self.path, headers=self.headers).json(), old)
        with patch.object(dictionary, "now_utc", return_value=dictionary.now_utc() + dictionary.STALE_FOR + timedelta(seconds=1)):
            self.assertEqual(self.client.get(self.path, headers=self.headers).status_code, 503)
        self.assertEqual(self.refresh(), "refreshed")
        self.assertEqual(self.client.get(self.path, headers=self.headers).json()["filters"][0]["options"][0]["value"], "ПОСУДА")
        with Session(self.engine) as db:
            product_id = db.scalar(text("SELECT id FROM products"))
            routes.delete_products([product_id], db)
        self.assertEqual(self.refresh(), "refreshed")
        self.assertEqual(self.client.get(self.path, headers=self.headers).json(), {"filters": []})
