import logging
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.routes import router
from app.api.device_access import proxy_router, router as device_router
from app.api.internal_routes import history_router, router as internal_router
from app.core.config import settings
from app.db.schema_migrations import ensure_price_columns, ensure_product_columns
from app.db.session import Base, SessionLocal, engine
from app.models import catalog  # noqa: F401
from app.services.xml_auto_import import start_worker
from app.services.catalog_dictionary import start_dictionary_worker
from app.services import monthly_promotion  # noqa: F401 — регистрирует журнал изменений

logging.basicConfig(level=logging.INFO)
Base.metadata.create_all(bind=engine)
ensure_product_columns(engine)
ensure_price_columns(engine)

Path(settings.upload_dir).mkdir(parents=True, exist_ok=True)

app = FastAPI(
    title=settings.app_name,
    root_path=settings.normalized_base_path,
    docs_url="/api/docs" if settings.enable_api_docs else None,
    redoc_url="/api/redoc" if settings.enable_api_docs else None,
    openapi_url="/api/openapi.json" if settings.enable_api_docs else None,
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.parsed_cors_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Content-Type", "Authorization", "X-Internal-Token", "X-CSRF-Token"],
)
app.include_router(router, prefix="/api")
app.include_router(device_router, prefix="/api")
app.include_router(proxy_router, prefix="/api")
app.include_router(internal_router, prefix="/api")
app.include_router(history_router, prefix="/api")

@app.on_event("startup")
def start_xml_auto_import() -> None:
    import os

    if os.environ.get("VR_BACKGROUND_JOBS_ENABLED", "0") != "1":
        return

    start_dictionary_worker()
    with SessionLocal() as db:
        monthly_promotion.initialize_promotion_snapshot(db)
    start_worker()
