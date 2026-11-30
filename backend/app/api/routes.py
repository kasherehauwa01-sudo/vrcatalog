import csv
import hashlib
import json
import re
import logging
from math import ceil
import secrets
import tempfile
import time
import uuid
import gc
from datetime import date, datetime, timedelta
from copy import copy
from contextlib import suppress
from concurrent.futures import ThreadPoolExecutor, wait
from io import StringIO, BytesIO
from pathlib import Path
from threading import Lock
from urllib.parse import quote, urlsplit, urlunsplit
from urllib.request import Request as UrlRequest, urlopen
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile

from typing import Annotated, Any, Callable, Literal

from fastapi import APIRouter, Body, Depends, File, Header, HTTPException, Query, Request, Response as FastAPIResponse, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from starlette.background import BackgroundTask
from openpyxl import Workbook
from openpyxl.drawing.image import Image as ExcelImage
from openpyxl.drawing.spreadsheet_drawing import AnchorMarker, OneCellAnchor
from openpyxl.drawing.xdr import XDRPositiveSize2D
from openpyxl.utils import get_column_letter
from openpyxl.utils.units import pixels_to_EMU
from PIL import Image as PillowImage, ImageDraw
import xlsxwriter
from sqlalchemy import func
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, selectinload

from app.db.session import SessionLocal, get_db
from app.core.config import settings
from app.core.admin_auth import COOKIE_NAME, check_heavy_request_limit, check_login_rate_limit, create_admin_session, require_admin, require_heavy_admin, rotate_csrf, verify_admin_password
from app.importer.xml_importer import XMLCatalogImporter, public_image_url
from app.models.catalog import Favorite, HistorySnapshot, Notification, NotificationEmailHistory, Product, ProductTypeSetting, ServiceLog, Stock, ViewHistory, WarehouseSetting
from app.models.catalog import AdminSession
from app.schemas.catalog import AdminLoginIn
from app.schemas.analytics_lookup import AnalyticsLookupRequest, AnalyticsLookupResponse
from app.services.analytics_lookup import analytics_product_lookup
from app.schemas.catalog import AnalogSelectionSettingIn, AnalogSelectionSettingOut, AutoImportStateOut, DynamicAnalogOut, FtpConnectionTestOut, HistorySettingOut, HistorySettingUpdateIn, HistorySnapshotDetailOut, HistorySnapshotPreviewOut, HistorySnapshotSummaryOut, IntegrationBatchProductsRequest, IntegrationBatchProductsResponse, IntegrationBrandsResponse, IntegrationCatalogNode, IntegrationCategoryMapResponse, IntegrationFiltersResponse, IntegrationProductSearchRequest, IntegrationProductSearchResponse, MailSettingIn, MailSettingOut, MetaOut, NotificationHistoryOut, NotificationOut, PhotoReportDownloadIn, PhotoReportPageOut, ProductDetailOut, ProductListOut, ProductPageOut, ProductTypeUpdateIn, ScenarioRunOut, ScenarioSettingIn, ScenarioSettingOut, ScenarioSummaryOut, ServiceLogOut, TestMailIn, WarehouseSettingIn, WarehouseSettingOut, ProductTypeSettingIn, ProductTypeSettingOut, XmlServerSettingIn, XmlServerSettingOut
from app.services.analogs import available_characteristics, find_product_analogs, get_analog_settings, primary_properties
from app.services.catalog import catalog_product_query, decorate, folder_paths, integration_batch_product_info, integration_brands, integration_catalog_tree, integration_filter_definitions, integration_filter_options, integration_product_category_map, integration_product_search, list_filters, meta, product_query, paginated_products, product_type_name
from app.services.logging import add_log
from app.services.catalog_dictionary import DictionaryUnavailable, mark_dictionaries_dirty, read_dictionary
from app.services.export_layout import (
    FORM_HEADERS, PRICE_PAIRS, PURCHASE_PRICE_TYPE, adjusted_price, archive_name,
    export_plan, export_prices, export_stocks, form_columns, form_price,
    markup_ratio, promotion_product_ids, restrict_export_product_ids,
)
from app.services.export_links import MAX_SHEET_HYPERLINKS, primary_image_links, product_site_link
from app.services.export_image_cache import maintain_export_image_cache_safely
from app.services.xml_auto_import import get_auto_import_state, get_xml_server_setting, start_manual_import, test_connection
from app.schemas.catalog_search import CatalogCodeBatch, CatalogExportSelection
from app.services import unneeded_folder
from app.services.monthly_promotion import check_connection as check_mail_connection, encrypt_password, get_mail_setting, get_scenario_setting, recipients as scenario_recipients, run_scenario, send_email
from app.services.photo_report import create_photo_archive, photo_report_page
from app.services.product_history import SNAPSHOT_TYPE, create_snapshot, get_history_setting, list_snapshots, manual_period, snapshot_by_period, snapshot_preview

router = APIRouter()

# Одновременная генерация нескольких файлов с фотографиями может исчерпать
# память контейнера и привести к 502 от nginx, поэтому задания выполняются по одному.
export_executor = ThreadPoolExecutor(max_workers=1)
export_jobs: dict[str, dict[str, Any]] = {}
export_jobs_lock = Lock()
EXPORT_JOB_TTL_SECONDS = 60 * 60
EXPORT_DOWNLOAD_CHUNK_SIZE = 2 * 1024 * 1024
# openpyxl хранит каждую картинку в памяти до сохранения книги. Ограничение
# защищает backend от OOM на больших каталогах; остальные фото остаются ссылками.
MAX_EMBEDDED_EXPORT_IMAGES = 10_000
EXPORT_PRODUCT_BATCH_SIZE = 100
EXPORT_PHOTO_ROWS_PER_SHEET = 5000

logger = logging.getLogger(__name__)
EXPORT_PAGINATION_KEYS = {"page", "page_size", "pageSize", "limit", "offset", "skip", "sort", "order"}


def filtered_product_ids_subquery(db: Session, params: dict):
    """Возвращает уникальные ID выбранных товаров или всей отфильтрованной выдачи."""
    if (product_ids := params.get("product_ids")) is not None:
        return db.query(Product.id.label("product_id")).filter(Product.id.in_(product_ids)).subquery()
    filter_params = {key: value for key, value in params.items() if key not in EXPORT_PAGINATION_KEYS}
    return (
        catalog_product_query(db, filter_params, eager_load=False)
        .order_by(None)
        .with_entities(Product.id.label("product_id"))
        .distinct()
        .subquery()
    )

@router.get("/health")
def health():
    return {"status": "ok"}


@router.post("/admin/login")
def admin_login(payload: AdminLoginIn, request: Request, response: FastAPIResponse, db: Session = Depends(get_db)):
    client = request.headers.get("x-real-ip") or (request.client.host if request.client else "unknown")
    check_login_rate_limit(client)
    if not verify_admin_password(payload.password):
        raise HTTPException(401, "Неверные учетные данные")
    session_token, csrf_token, _ = create_admin_session(db)
    response.set_cookie(
        COOKIE_NAME,
        session_token,
        max_age=settings.admin_session_hours * 3600,
        httponly=True,
        secure=settings.environment.casefold() == "production",
        samesite="lax",
        path="/",
    )
    return {"authenticated": True, "csrf_token": csrf_token}


@router.get("/admin/session")
def admin_session(session: AdminSession = Depends(require_admin), db: Session = Depends(get_db)):
    return {"authenticated": True, "csrf_token": rotate_csrf(db, session)}


@router.post("/admin/logout")
def admin_logout(
    response: FastAPIResponse,
    session: AdminSession = Depends(require_admin),
    db: Session = Depends(get_db),
):
    db.delete(session)
    db.commit()
    response.delete_cookie(COOKIE_NAME, path="/")
    return {"authenticated": False}


def require_integration_token(authorization: str | None) -> None:
    """Проверяет межсервисный Bearer token, не раскрывая его в логах и ответах."""
    if not authorization:
        raise HTTPException(401, "Требуется Bearer token")
    scheme, separator, provided_token = authorization.partition(" ")
    if not separator or scheme.casefold() != "bearer" or not provided_token.strip():
        raise HTTPException(403, "Недостаточно прав для доступа")
    if not settings.internal_api_token:
        raise HTTPException(403, "Межсервисный API не настроен")
    if not secrets.compare_digest(provided_token.strip(), settings.internal_api_token):
        raise HTTPException(403, "Недостаточно прав для доступа")


def directory_response(endpoint, operation):
    started = time.perf_counter()
    try:
        data, cache = operation()
    except (DictionaryUnavailable, SQLAlchemyError) as error:
        cache = str(error) if isinstance(error, DictionaryUnavailable) else "unavailable"
        logger.warning("catalog_directory endpoint=%s cache=%s error=%s elapsed_ms=%.1f",
                       endpoint, cache, type(error).__name__, (time.perf_counter() - started) * 1000)
        raise HTTPException(503, "Справочник каталога временно недоступен",
                            headers={"Retry-After": "30"}) from None
    logger.info("catalog_directory endpoint=%s cache=%s elapsed_ms=%.1f",
                endpoint, cache, (time.perf_counter() - started) * 1000)
    return data


@router.get("/integration/product-filters", response_model=IntegrationFiltersResponse)
def integration_product_filters(
    db: Session = Depends(get_db),
    authorization: Annotated[str | None, Header()] = None,
):
    require_integration_token(authorization)
    return {"filters": directory_response("integration/product-filters",
                                          lambda: read_dictionary(db, "filters", integration_filter_definitions))}


@router.get("/integration/catalog-tree", response_model=list[IntegrationCatalogNode])
def integration_catalog_tree_endpoint(
    db: Session = Depends(get_db),
    authorization: Annotated[str | None, Header()] = None,
):
    require_integration_token(authorization)
    return directory_response("integration/catalog-tree", lambda: (integration_catalog_tree(db), "live"))


@router.get("/integration/brands", response_model=IntegrationBrandsResponse)
def integration_brands_endpoint(
    search: Annotated[str, Query(max_length=255)] = "",
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=500)] = 100,
    db: Session = Depends(get_db),
    authorization: Annotated[str | None, Header()] = None,
):
    require_integration_token(authorization)
    values, total = integration_brands(db, search, page, page_size)
    return {
        "items": [{"value": value, "label": value} for value in values],
        "page": page,
        "page_size": page_size,
        "total": total,
        "pages": ceil(total / page_size) if total else 0,
    }


@router.get("/integration/product-filters/{filter_key}/options")
def integration_product_filter_options(
    filter_key: str,
    search: Annotated[str, Query(max_length=255)] = "",
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 50,
    db: Session = Depends(get_db),
    authorization: Annotated[str | None, Header()] = None,
):
    require_integration_token(authorization)
    try:
        values, total = directory_response("integration/product-filters/options",
                                           lambda: (integration_filter_options(db, filter_key, search, page, page_size), "live"))
    except KeyError as exc:
        raise HTTPException(422, f"Неизвестный фильтр: {filter_key}") from exc
    return {
        "items": [{"value": value, "label": value} for value in values],
        "total": total,
        "page": page,
        "page_size": page_size,
        "pages": ceil(total / page_size) if total else 0,
    }


@router.post("/integration/products/search", response_model=IntegrationProductSearchResponse)
def integration_products_search(
    request: IntegrationProductSearchRequest,
    db: Session = Depends(get_db),
    authorization: Annotated[str | None, Header()] = None,
):
    require_integration_token(authorization)
    try:
        products, total = integration_product_search(db, request)
    except KeyError as exc:
        raise HTTPException(422, f"Неизвестный фильтр: {exc.args[0]}") from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    return {
        "items": [
            {
                "id": product.id,
                "code": str(product.code),
                "article": str(product.article) if product.article is not None else None,
                "name": product.name,
                "image_url": public_image_url(product.images[0].image_url) if product.images else None,
                "category_id": product.section.strip() if product.section and product.section.strip() else None,
                "category_name": product.section.strip() if product.section and product.section.strip() else None,
                "brand": product.brand.strip() if product.brand and product.brand.strip() else None,
                "properties": [
                    {
                        "key": f"property:{item.name}",
                        "label": item.name.strip(),
                        "value": item.value or "",
                        "display_value": item.value or "",
                    }
                    for item in product.properties
                ],
            }
            for product in products
        ],
        "total": total,
        "page": request.page,
        "page_size": request.page_size,
        "pages": ceil(total / request.page_size) if total else 0,
    }


@router.post("/integration/products/batch-info", response_model=IntegrationBatchProductsResponse)
def integration_products_batch_info(
    request: IntegrationBatchProductsRequest,
    db: Session = Depends(get_db),
    authorization: Annotated[str | None, Header()] = None,
):
    try:
        require_integration_token(authorization)
    except HTTPException as exc:
        # Для batch-контракта Sales Journal любая ошибка Bearer-а является 401.
        raise HTTPException(401, exc.detail) from exc
    products, details_by_product_id = integration_batch_product_info(
        db,
        request.products,
    )
    property_aliases = {
        "brand": {"бренд", "brand"},
        "manufacturer": {"производитель", "manufacturer"},
        "category": {"категория", "category"},
        "material": {"материал", "material"},
    }

    def normalized_value(product, field: str):
        direct_fields = {
            "brand": product.brand,
            "manufacturer": product.manufacturer,
            "category": product.section,
            "material": product.material,
        }
        direct_value = (direct_fields[field] or "").strip()
        if direct_value:
            return direct_value
        return next((
            item["value"]
            for item in details_by_product_id[product.id]["properties"]
            if item["name"].casefold() in property_aliases[field]
        ), None)

    return {
        "items": [
            {
                "code": str(product.code),
                "article": str(product.article) if product.article is not None else None,
                "name": product.name,
                "horeca": any(
                    item["name"].casefold() == "horeca" and item["value"].casefold() == "horeca"
                    for item in details_by_product_id[product.id]["properties"]
                ),
                "image_url": public_image_url(details_by_product_id[product.id]["image_url"]),
                "brand": normalized_value(product, "brand"),
                "manufacturer": normalized_value(product, "manufacturer"),
                "category": normalized_value(product, "category"),
                "material": normalized_value(product, "material"),
                "properties": [
                    {
                        **item,
                        "value": product_type_name(item["value"]),
                    } if item["name"].casefold() in {"вид товара", "видтовара"} else item
                    for item in details_by_product_id[product.id]["properties"]
                ],
                "stocks": details_by_product_id[product.id]["stocks"],
                "prices": details_by_product_id[product.id]["prices"],
            }
            for product in products
        ]
    }


@router.post("/integration/products/analytics/lookup", response_model=AnalyticsLookupResponse)
def integration_products_analytics_lookup(
    request: AnalyticsLookupRequest,
    db: Session = Depends(get_db),
    authorization: Annotated[str | None, Header()] = None,
):
    require_integration_token(authorization)
    try:
        return analytics_product_lookup(db, request.items)
    except Exception:
        # The service logs only counters/timings. Never expose SQL, values or a traceback.
        raise HTTPException(500, "Не удалось получить характеристики товаров") from None


@router.post("/integration/products/category-map", response_model=IntegrationCategoryMapResponse)
def integration_products_category_map(
    request: IntegrationBatchProductsRequest,
    db: Session = Depends(get_db),
    authorization: Annotated[str | None, Header()] = None,
):
    """Возвращает категории без загрузки тяжёлых связей карточки товара."""
    require_integration_token(authorization)
    return {"items": integration_product_category_map(db, request.products)}


def _history_period(value: str) -> date:
    try:
        return date.fromisoformat(f"{value}-01")
    except ValueError as exc:
        raise HTTPException(422, "Период должен иметь формат YYYY-MM") from exc


def _history_summary(snapshot: HistorySnapshot) -> dict:
    return {
        "id": snapshot.id,
        "period": snapshot.period,
        "snapshot_type": snapshot.snapshot_type,
        "snapshot_name": "Акция месяца",
        "item_count": snapshot.item_count,
        "created_at": snapshot.created_at,
        "creation_source": snapshot.creation_source,
    }


@router.get("/history/monthly-promotion/settings", response_model=HistorySettingOut, dependencies=[Depends(require_admin)])
def history_settings(db: Session = Depends(get_db)):
    setting = get_history_setting(db)
    db.commit()
    return setting


@router.put("/history/monthly-promotion/settings", response_model=HistorySettingOut, dependencies=[Depends(require_admin)])
def update_history_settings(payload: HistorySettingUpdateIn, db: Session = Depends(get_db)):
    setting = get_history_setting(db)
    setting.save_for_next_month = payload.save_for_next_month
    db.commit()
    db.refresh(setting)
    return setting


@router.get("/history/monthly-promotion/preview", response_model=HistorySnapshotPreviewOut, dependencies=[Depends(require_admin)])
def history_snapshot_preview(period: str | None = None, db: Session = Depends(get_db)):
    setting = get_history_setting(db)
    today = (datetime.utcnow() + timedelta(hours=3)).date()
    target = _history_period(period) if period else manual_period(today, setting.save_for_next_month)
    result = snapshot_preview(db, target)
    db.commit()
    return result


@router.post("/history/monthly-promotion", response_model=HistorySnapshotSummaryOut, dependencies=[Depends(require_admin)])
def create_history_snapshot(period: str | None = None, db: Session = Depends(get_db)):
    setting = get_history_setting(db)
    today = (datetime.utcnow() + timedelta(hours=3)).date()
    target = _history_period(period) if period else manual_period(today, setting.save_for_next_month)
    snapshot, _ = create_snapshot(db, target, "manual", replace_existing=True)
    db.commit()
    db.refresh(snapshot)
    return _history_summary(snapshot)


@router.get("/history/monthly-promotion", response_model=list[HistorySnapshotSummaryOut], dependencies=[Depends(require_admin)])
def history_snapshots(db: Session = Depends(get_db)):
    return [_history_summary(snapshot) for snapshot in list_snapshots(db)]


@router.get("/history/monthly-promotion/{period}", response_model=HistorySnapshotDetailOut, dependencies=[Depends(require_admin)])
def history_snapshot(period: str, search: str = "", db: Session = Depends(get_db)):
    snapshot, items = snapshot_by_period(db, _history_period(period), search)
    if snapshot is None:
        raise HTTPException(404, "Исторический снимок не найден")
    return {**_history_summary(snapshot), "items": items}


@router.post("/import", response_model=MetaOut, dependencies=[Depends(require_heavy_admin)])
def upload_xml(file: UploadFile = File(...), db: Session = Depends(get_db)):
    if not (file.filename or "").lower().endswith(".xml"):
        raise HTTPException(400, "Загрузите XML-файл")
    limit = settings.max_xml_upload_mb * 1024 * 1024
    written = 0
    temporary = tempfile.NamedTemporaryFile(delete=False, suffix=".xml")
    path = Path(temporary.name)
    try:
        with temporary:
            while chunk := file.file.read(1024 * 1024):
                written += len(chunk)
                if written > limit:
                    raise HTTPException(413, "XML-файл превышает допустимый размер")
                temporary.write(chunk)
        if not written:
            raise HTTPException(400, "XML-файл пуст")
        XMLCatalogImporter().import_file(db, path, file.filename)
    except HTTPException:
        raise
    except Exception:
        logger.exception("Ошибка ручного XML-импорта")
        raise HTTPException(400, "Не удалось обработать XML-файл") from None
    finally:
        path.unlink(missing_ok=True)
    return meta(db)

@router.get("/products", response_model=list[ProductListOut], response_model_exclude_none=True)
def products(db: Session = Depends(get_db), limit: Annotated[int, Query(ge=1, le=10000)] = 60, offset: Annotated[int, Query(ge=0)] = 0, search: str | None = None, section: str | None = None, category: str | None = None, folder: Annotated[list[str] | None, Query()] = None, manufacturer: str | None = None, brand: str | None = None, manager: str | None = None, country: str | None = None, material: str | None = None, color: str | None = None, in_stock: str | None = None, price_min: str | None = None, price_max: str | None = None, stock_min: str | None = None, stock_max: str | None = None, warehouse: str | None = None, product_type: str | None = None, only_new: Annotated[bool, Query(alias="onlyNew")] = False, property: str | None = None, property_value: str | None = None, authorization: Annotated[str | None, Header()] = None, x_internal_token: Annotated[str | None, Header()] = None):
    if (property is None) != (property_value is None):
        raise HTTPException(422, "Параметры property и property_value должны передаваться вместе")
    if property is not None:
        configured_token = settings.internal_api_token
        if not configured_token:
            raise HTTPException(401, "Межсервисный API не настроен")
        if authorization and not authorization.lower().startswith("bearer "):
            raise HTTPException(403, "Недостаточно прав для доступа")
        bearer_token = authorization[7:].strip() if authorization and authorization.lower().startswith("bearer ") else None
        provided_token = bearer_token or x_internal_token
        if not authorization and not x_internal_token:
            raise HTTPException(401, "Требуется Bearer token")
        if not provided_token:
            raise HTTPException(403, "Недостаточно прав для доступа")
        if not secrets.compare_digest(provided_token, configured_token):
            raise HTTPException(403, "Недостаточно прав для доступа")
    params = {
        "search": search, "section": section, "category": category, "folder": folder, "manufacturer": manufacturer,
        "brand": brand, "manager": manager, "country": country,
        "material": material, "color": color, "in_stock": in_stock,
        "price_min": price_min, "price_max": price_max,
        "stock_min": stock_min, "stock_max": stock_max,
        "warehouse": warehouse, "product_type": product_type,
        "only_new": only_new, "property": property,
        "property_value": property_value,
    }
    type_names = {item.code: item.name for item in db.query(ProductTypeSetting).all()}
    matched_products = product_query(db, params).offset(offset).limit(limit).all()
    if property is not None:
        normalized_name = property.strip().casefold()
        normalized_value = property_value.strip().casefold()
        return JSONResponse([
            {
                "id": product.id,
                "article": product.article,
                "code": product.code,
                "name": product.name,
                "properties": {
                    item.name.strip(): (item.value or "").strip()
                    for item in product.properties
                    if item.name.strip().casefold() == normalized_name
                    and (item.value or "").strip().casefold() == normalized_value
                },
            }
            for product in matched_products
        ])
    return [decorate(p, type_names) for p in matched_products]


@router.get("/products/count")
def products_count(db: Session = Depends(get_db), search: str | None = None, section: str | None = None, category: str | None = None, folder: Annotated[list[str] | None, Query()] = None, manufacturer: str | None = None, brand: str | None = None, manager: str | None = None, country: str | None = None, material: str | None = None, color: str | None = None, in_stock: str | None = None, price_min: str | None = None, price_max: str | None = None, stock_min: str | None = None, stock_max: str | None = None, warehouse: str | None = None, product_type: str | None = None, only_new: Annotated[bool, Query(alias="onlyNew")] = False):
    params = locals(); params.pop("db")
    return {"count": product_query(db, params).count()}


@router.post("/products/search", response_model=ProductPageOut)
@router.get("/products/search", response_model=ProductPageOut)
def search_products(
    db: Session = Depends(get_db),
    search: Annotated[str | None, Query(max_length=255)] = None,
    id: Annotated[int | None, Query(ge=1)] = None,
    name: Annotated[str | None, Query(max_length=512)] = None,
    code: Annotated[str | None, Query(max_length=2000)] = None,
    article: Annotated[str | None, Query(max_length=2000)] = None,
    barcode: Annotated[str | None, Query(max_length=2000)] = None,
    section: Annotated[str | None, Query(max_length=2000)] = None,
    category: Annotated[str | None, Query(max_length=2000)] = None,
    folder: Annotated[list[str] | None, Query()] = None,
    manufacturer: Annotated[str | None, Query(max_length=2000)] = None,
    brand: Annotated[str | None, Query(max_length=2000)] = None,
    manager: Annotated[str | None, Query(max_length=2000)] = None,
    country: Annotated[str | None, Query(max_length=2000)] = None,
    material: Annotated[str | None, Query(max_length=2000)] = None,
    color: Annotated[str | None, Query(max_length=2000)] = None,
    product_type: Annotated[str | None, Query(alias="productType", max_length=2000)] = None,
    warehouse: Annotated[str | None, Query(max_length=2000)] = None,
    availability: Literal["all", "in_stock", "out_of_stock"] = "all",
    in_stock_only: Annotated[bool, Query(alias="inStockOnly")] = True,
    exclude_yyy: Annotated[bool, Query(alias="excludeYyy")] = True,
    only_new: Annotated[bool, Query(alias="onlyNew")] = False,
    quantity_from: Annotated[float | None, Query(alias="quantityFrom")] = None,
    quantity_to: Annotated[float | None, Query(alias="quantityTo")] = None,
    price_from: Annotated[float | None, Query(alias="priceFrom", ge=0)] = None,
    price_to: Annotated[float | None, Query(alias="priceTo", ge=0)] = None,
    property: Annotated[list[str] | None, Query()] = None,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(alias="pageSize")] = 100,
    sort: Literal["updated_at", "is_new", "id", "name", "article", "code", "price", "quantity"] = "updated_at",
    order: Literal["asc", "desc"] | None = None,
    code_batch: Annotated[CatalogCodeBatch | None, Body()] = None,
):
    if code_batch is not None:
        if code is not None:
            raise HTTPException(422, "Передайте коды либо в URL, либо в теле запроса")
        code = code_batch.code
    if page_size not in {20, 50, 100}:
        raise HTTPException(422, "pageSize должен быть равен 20, 50 или 100")
    if quantity_from is not None and quantity_to is not None and quantity_from > quantity_to:
        raise HTTPException(422, "Минимальное количество не может быть больше максимального")
    if price_from is not None and price_to is not None and price_from > price_to:
        raise HTTPException(422, "Минимальная цена не может быть больше максимальной")
    properties: dict[str, list[str]] = {}
    for item in property or []:
        property_name, separator, value = item.partition(":")
        if not separator or not property_name.strip() or not value.strip():
            raise HTTPException(422, "Свойство должно иметь формат «Название:Значение»")
        properties.setdefault(property_name.strip(), []).append(value.strip())
    params = {
        "search": search,
        "id": id,
        "name": name,
        "code": code,
        "article": article,
        "barcode": barcode,
        "section": section, "category": category, "folder": folder,
        "manufacturer": manufacturer,
        "brand": brand,
        "manager": manager,
        "country": country,
        "material": material,
        "color": color,
        "product_type": product_type,
        "warehouse": warehouse,
        "availability": availability,
        "in_stock_only": in_stock_only,
        "exclude_yyy": exclude_yyy,
        "only_new": only_new,
        "quantity_from": quantity_from,
        "quantity_to": quantity_to,
        "price_from": price_from,
        "price_to": price_to,
        "properties": properties,
        "page": page,
        "page_size": page_size,
        "sort": sort,
        "order": order,
    }
    items, pagination = paginated_products(db, params)
    type_names = {item.code: item.name for item in db.query(ProductTypeSetting).all()}
    return {"items": [decorate(item, type_names) for item in items], "pagination": pagination}


@router.post("/reports/photos", response_model=PhotoReportPageOut)
@router.get("/reports/photos", response_model=PhotoReportPageOut)
def report_photos(
    db: Session = Depends(get_db),
    search: Annotated[str | None, Query(max_length=255)] = None,
    id: Annotated[int | None, Query(ge=1)] = None,
    name: Annotated[str | None, Query(max_length=512)] = None,
    code: Annotated[str | None, Query(max_length=2000)] = None,
    article: Annotated[str | None, Query(max_length=2000)] = None,
    barcode: Annotated[str | None, Query(max_length=2000)] = None,
    section: Annotated[str | None, Query(max_length=2000)] = None,
    category: Annotated[str | None, Query(max_length=2000)] = None,
    folder: Annotated[list[str] | None, Query()] = None,
    manufacturer: Annotated[str | None, Query(max_length=2000)] = None,
    brand: Annotated[str | None, Query(max_length=2000)] = None,
    manager: Annotated[str | None, Query(max_length=2000)] = None,
    country: Annotated[str | None, Query(max_length=2000)] = None,
    material: Annotated[str | None, Query(max_length=2000)] = None,
    color: Annotated[str | None, Query(max_length=2000)] = None,
    product_type: Annotated[str | None, Query(alias="productType", max_length=2000)] = None,
    warehouse: Annotated[str | None, Query(max_length=2000)] = None,
    availability: Literal["all", "in_stock", "out_of_stock"] = "all",
    in_stock_only: Annotated[bool, Query(alias="inStockOnly")] = True,
    exclude_yyy: Annotated[bool, Query(alias="excludeYyy")] = True,
    only_new: Annotated[bool, Query(alias="onlyNew")] = False,
    quantity_from: Annotated[float | None, Query(alias="quantityFrom")] = None,
    quantity_to: Annotated[float | None, Query(alias="quantityTo")] = None,
    price_from: Annotated[float | None, Query(alias="priceFrom", ge=0)] = None,
    price_to: Annotated[float | None, Query(alias="priceTo", ge=0)] = None,
    property: Annotated[list[str] | None, Query()] = None,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(alias="pageSize", ge=20, le=100)] = 50,
    code_batch: Annotated[CatalogCodeBatch | None, Body()] = None,
):
    if code_batch is not None:
        if code is not None:
            raise HTTPException(422, "Передайте коды либо в URL, либо в теле запроса")
        code = code_batch.code
    if quantity_from is not None and quantity_to is not None and quantity_from > quantity_to:
        raise HTTPException(422, "Минимальное количество не может быть больше максимального")
    if price_from is not None and price_to is not None and price_from > price_to:
        raise HTTPException(422, "Минимальная цена не может быть больше максимальной")
    properties: dict[str, list[str]] = {}
    for item in property or []:
        property_name, separator, value = item.partition(":")
        if not separator or not property_name.strip() or not value.strip():
            raise HTTPException(422, "Свойство должно иметь формат «Название:Значение»")
        properties.setdefault(property_name.strip(), []).append(value.strip())
    params = {
        "search": search, "id": id, "name": name, "code": code, "article": article,
        "barcode": barcode, "section": section, "category": category, "folder": folder, "manufacturer": manufacturer,
        "brand": brand, "manager": manager, "country": country, "material": material,
        "color": color, "product_type": product_type, "warehouse": warehouse,
        "availability": availability, "in_stock_only": in_stock_only,
        "exclude_yyy": exclude_yyy, "only_new": only_new,
        "quantity_from": quantity_from, "quantity_to": quantity_to,
        "price_from": price_from, "price_to": price_to, "properties": properties,
    }
    return photo_report_page(db, params, page, page_size)


@router.post("/reports/photos/download", dependencies=[Depends(require_heavy_admin)])
def download_report_photos(payload: PhotoReportDownloadIn, db: Session = Depends(get_db)):
    try:
        archive_path, _ = create_photo_archive(db, payload.images)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    return FileResponse(
        archive_path,
        filename=f"photos_{date.today().isoformat()}.zip",
        media_type="application/zip",
        background=BackgroundTask(archive_path.unlink, missing_ok=True),
    )

@router.delete("/products", dependencies=[Depends(require_admin)])
def delete_products(product_ids: list[int] = Body(...), db: Session = Depends(get_db)):
    deleted = db.query(Product).filter(Product.id.in_(product_ids)).delete(synchronize_session=False)
    add_log(db, "products_delete", f"Удалено товаров: {deleted}")
    if deleted:
        mark_dictionaries_dirty(db)
    db.commit()
    return {"deleted": deleted}

@router.get("/products/{product_id}", response_model=ProductDetailOut)
def product_detail(product_id: int, db: Session = Depends(get_db)):
    product = db.query(Product).options(selectinload(Product.prices), selectinload(Product.stocks), selectinload(Product.properties), selectinload(Product.analogs), selectinload(Product.barcodes), selectinload(Product.images)).get(product_id)
    if not product:
        raise HTTPException(404, "Товар не найден")
    db.add(ViewHistory(product_id=product_id)); db.commit()
    type_names = {item.code: item.name for item in db.query(ProductTypeSetting).all()}
    warehouse_names = {item.code: item.name for item in db.query(WarehouseSetting).all()}
    for stock in product.stocks:
        stock.warehouse_name = warehouse_names.get(stock.warehouse, stock.warehouse)
    return decorate(product, type_names)


@router.get("/products/{product_id}/dynamic-analogs", response_model=list[DynamicAnalogOut])
def product_dynamic_analogs(product_id: int, show_all: bool = False, db: Session = Depends(get_db)):
    # В карточке показываем не более десяти позиций, а отдельное окно получает
    # полный перечень, прошедший установленный минимальный процент похожести.
    analogs = find_product_analogs(
        db,
        product_id,
        include_all=show_all,
        maximum_analogs=10,
    )
    if analogs is None:
        raise HTTPException(404, "Товар не найден")
    result = []
    for item in analogs:
        product = item.product
        retail = next((price.value for price in product.prices if "рознич" in price.price_type.lower()), product.prices[0].value if product.prices else None)
        result.append({
            "id": product.id, "code": product.code, "article": product.article,
            "name": product.name, "similarity": item.similarity,
            "retail_price": retail,
            "image_url": product.images[0].image_url if product.images else None,
            "matched": item.matched, "unmatched": item.unmatched,
        })
    return result


@router.get("/analog-selection-settings", response_model=AnalogSelectionSettingOut)
def analog_selection_settings(db: Session = Depends(get_db)):
    setting = get_analog_settings(db)
    return {
        "primary_properties": primary_properties(setting),
        "minimum_similarity": setting.minimum_similarity,
        "maximum_analogs": setting.maximum_analogs,
        "available_properties": available_characteristics(db),
    }


@router.put("/analog-selection-settings", response_model=AnalogSelectionSettingOut, dependencies=[Depends(require_admin)])
def update_analog_selection_settings(payload: AnalogSelectionSettingIn, db: Session = Depends(get_db)):
    setting = get_analog_settings(db)
    setting.primary_properties_json = json.dumps(payload.primary_properties, ensure_ascii=False)
    setting.minimum_similarity = payload.minimum_similarity
    setting.maximum_analogs = payload.maximum_analogs
    add_log(db, "analog_selection_settings_updated", json.dumps(payload.model_dump(), ensure_ascii=False))
    db.commit()
    return analog_selection_settings(db)


@router.patch("/products/{product_id}/product-type", dependencies=[Depends(require_admin)])
def update_product_product_type(product_id: int, payload: ProductTypeUpdateIn, db: Session = Depends(get_db)):
    product = db.get(Product, product_id)
    if not product:
        raise HTTPException(404, "Товар не найден")
    db.info["change_source"] = "manual"
    product.product_type = payload.product_type.strip() if payload.product_type else None
    db.commit()
    return {"ok": True, "product_type": product.product_type}


@router.get("/xml-server-settings", response_model=XmlServerSettingOut, dependencies=[Depends(require_admin)])
def xml_server_settings(db: Session = Depends(get_db)):
    setting = get_xml_server_setting(db)
    return {
        "id": setting.id, "protocol": setting.protocol, "host": setting.host,
        "port": setting.port, "username": setting.username,
        "password_configured": bool(setting.encrypted_password), "xml_dir": setting.xml_dir,
        "connection_attempts": setting.connection_attempts,
        "retry_delay_seconds": setting.retry_delay_seconds,
        "created_at": setting.created_at, "updated_at": setting.updated_at,
    }

@router.put("/xml-server-settings", response_model=XmlServerSettingOut, dependencies=[Depends(require_admin)])
def update_xml_server_settings(payload: XmlServerSettingIn, db: Session = Depends(get_db)):
    if payload.protocol.upper() != "FTP":
        raise HTTPException(400, "Пока поддерживается только FTP")
    setting = get_xml_server_setting(db)
    setting.protocol = payload.protocol.upper()
    setting.host = payload.host.strip()
    setting.port = payload.port
    setting.username = payload.username.strip()
    if payload.password:
        from app.core.credentials import encrypt_secret
        setting.encrypted_password = encrypt_secret(payload.password)
        setting.password = ""
    setting.xml_dir = payload.xml_dir.strip() or "/"
    setting.connection_attempts = payload.connection_attempts
    setting.retry_delay_seconds = payload.retry_delay_seconds
    db.commit()
    db.refresh(setting)
    return xml_server_settings(db)

@router.post("/xml-server-settings/test", response_model=FtpConnectionTestOut, dependencies=[Depends(require_heavy_admin)])
def test_xml_server_settings(db: Session = Depends(get_db)):
    success, message = test_connection(db)
    return {"success": success, "message": message}


def mail_setting_response(item) -> dict:
    return {
        "smtp_host": item.smtp_host,
        "smtp_port": item.smtp_port,
        "encryption": item.encryption,
        "username": item.username,
        "password_configured": bool(item.encrypted_password),
        "sender_name": item.sender_name,
        "sender_email": item.sender_email,
        "connection_status": item.connection_status,
        "last_success_at": item.last_success_at,
        "last_sent_at": item.last_sent_at,
        "last_error": item.last_error,
    }


@router.get("/mail-settings", response_model=MailSettingOut, dependencies=[Depends(require_admin)])
def mail_settings(db: Session = Depends(get_db)):
    return mail_setting_response(get_mail_setting(db))


@router.put("/mail-settings", response_model=MailSettingOut, dependencies=[Depends(require_admin)])
def update_mail_settings(payload: MailSettingIn, db: Session = Depends(get_db)):
    item = get_mail_setting(db)
    for field in ("smtp_host", "smtp_port", "encryption", "username", "sender_name", "sender_email"):
        setattr(item, field, getattr(payload, field))
    if payload.password:
        item.encrypted_password = encrypt_password(payload.password)
    db.commit()
    check_mail_connection(db, item)
    return mail_setting_response(item)


@router.post("/mail-settings/test", dependencies=[Depends(require_heavy_admin)])
def send_test_mail(payload: TestMailIn, db: Session = Depends(get_db)):
    try:
        send_email(db, [payload.email], "Тест уведомлений VR Catalog", "<h2>Тестовое письмо отправлено успешно</h2>")
        db.commit()
        return {"success": True, "message": "Тестовое письмо отправлено успешно."}
    except Exception:
        db.rollback()
        logger.exception("Ошибка отправки тестового письма")
        item = get_mail_setting(db)
        item.connection_status = "error"
        item.last_error = "Ошибка отправки тестового письма"
        db.commit()
        return {"success": False, "message": "Не удалось отправить тестовое письмо."}


@router.get("/notification-scenarios/unneeded-folder", response_model=ScenarioSettingOut, dependencies=[Depends(require_admin)])
def unneeded_folder_settings(db: Session = Depends(get_db)):
    item = unneeded_folder.get_setting(db)
    db.commit()
    return {"code": item.code, "enabled": item.enabled, "send_time": item.send_time, "recipients": scenario_recipients(item)}


@router.put("/notification-scenarios/unneeded-folder", response_model=ScenarioSettingOut, dependencies=[Depends(require_admin)])
def update_unneeded_folder_settings(payload: ScenarioSettingIn, db: Session = Depends(get_db)):
    targets = list(dict.fromkeys(email.strip() for email in payload.recipients if email.strip()))
    if any(not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email) for email in targets):
        raise HTTPException(422, "Укажите корректные email адреса")
    item = unneeded_folder.get_setting(db)
    unneeded_folder.set_enabled(db, item, payload.enabled)
    item.send_time = payload.send_time
    item.recipients_json = json.dumps(targets, ensure_ascii=False)
    db.commit()
    return {"code": item.code, "enabled": item.enabled, "send_time": item.send_time, "recipients": targets}


@router.get("/notification-scenarios/monthly-promotion", response_model=ScenarioSettingOut, dependencies=[Depends(require_admin)])
def monthly_promotion_settings(db: Session = Depends(get_db)):
    item = get_scenario_setting(db)
    return {"code": item.code, "enabled": item.enabled, "send_time": item.send_time, "recipients": scenario_recipients(item)}


@router.get("/notification-scenarios", response_model=list[ScenarioSummaryOut], dependencies=[Depends(require_admin)])
def notification_scenarios(db: Session = Depends(get_db)):
    item = get_scenario_setting(db)
    extra = unneeded_folder.get_setting(db)
    db.commit()
    return [{"code": item.code, "name": "Акция месяца", "enabled": item.enabled},
            {"code": extra.code, "name": unneeded_folder.NAME, "enabled": extra.enabled}]


@router.patch("/notification-scenarios/{code}/enabled", response_model=ScenarioSummaryOut, dependencies=[Depends(require_admin)])
def toggle_notification_scenario(code: str, enabled: bool = Body(embed=True), db: Session = Depends(get_db)):
    if code == unneeded_folder.CODE:
        item = unneeded_folder.get_setting(db)
        unneeded_folder.set_enabled(db, item, enabled)
        db.commit()
        return {"code": item.code, "name": unneeded_folder.NAME, "enabled": item.enabled}
    if code != "monthly_promotion":
        raise HTTPException(404, "Сценарий не найден")
    item = get_scenario_setting(db)
    item.enabled = enabled
    add_log(db, "notification_scenario_toggled", json.dumps({"scenario": code, "enabled": enabled}, ensure_ascii=False))
    db.commit()
    return {"code": item.code, "name": "Акция месяца", "enabled": item.enabled}


@router.put("/notification-scenarios/monthly-promotion", response_model=ScenarioSettingOut, dependencies=[Depends(require_admin)])
def update_monthly_promotion_settings(payload: ScenarioSettingIn, db: Session = Depends(get_db)):
    item = get_scenario_setting(db)
    item.enabled = payload.enabled
    item.send_time = payload.send_time
    item.recipients_json = json.dumps(list(dict.fromkeys(payload.recipients)), ensure_ascii=False)
    add_log(db, "notification_scenario_updated", json.dumps({"scenario": item.code, "send_time": item.send_time, "recipients": len(payload.recipients)}, ensure_ascii=False))
    db.commit()
    return {"code": item.code, "enabled": item.enabled, "send_time": item.send_time, "recipients": scenario_recipients(item)}


@router.post("/notification-scenarios/monthly-promotion/run", response_model=ScenarioRunOut, dependencies=[Depends(require_heavy_admin)])
def run_monthly_promotion(db: Session = Depends(get_db)):
    result = run_scenario(db)
    if result.get("status") == "error":
        result["error"] = "Не удалось выполнить сценарий уведомления"
    return result


@router.get("/notification-scenarios/monthly-promotion/preview", response_model=ScenarioRunOut, dependencies=[Depends(require_admin)])
def preview_monthly_promotion(db: Session = Depends(get_db)):
    from app.models.catalog import ProductTypeChange
    from app.services.monthly_promotion import build_preview, consolidate_changes
    changes = consolidate_changes(db.query(ProductTypeChange).filter(ProductTypeChange.processed.is_(False)).order_by(ProductTypeChange.changed_at).all())
    html = build_preview(changes)
    add_log(db, "notification_scenario_preview", json.dumps({"scenario": "monthly_promotion", "changes": len(changes)}, ensure_ascii=False))
    db.commit()
    return {"status": "preview", "changes": len(changes), "sent": 0, "recipients": scenario_recipients(get_scenario_setting(db)), "html": html}


@router.get("/notification-scenarios/{code}/history", response_model=list[NotificationHistoryOut], dependencies=[Depends(require_admin)])
def notification_scenario_history(
    code: str,
    search: str = "",
    status: Literal["all", "sent", "error"] = "all",
    db: Session = Depends(get_db),
):
    query = db.query(NotificationEmailHistory).filter(NotificationEmailHistory.scenario_code == code)
    if search.strip():
        query = query.filter(NotificationEmailHistory.recipients_json.ilike(f"%{search.strip()}%"))
    if status != "all":
        query = query.filter(NotificationEmailHistory.status == status)
    rows = query.order_by(NotificationEmailHistory.sent_at.desc(), NotificationEmailHistory.id.desc()).limit(500).all()
    result = []
    for item in rows:
        result.append({
            "id": item.id, "scenario_code": item.scenario_code, "sent_at": item.sent_at,
            "recipients": json.loads(item.recipients_json), "subject": item.subject,
            "body_html": item.body_html, "status": item.status, "error_message": item.error_message,
            "duration_ms": item.duration_ms,
        })
    return result

@router.get("/auto-import-state", response_model=AutoImportStateOut, dependencies=[Depends(require_admin)])
def auto_import_state(db: Session = Depends(get_db)):
    return get_auto_import_state(db)

@router.post("/auto-import/run", dependencies=[Depends(require_heavy_admin)])
def run_auto_import_now():
    started = start_manual_import()
    return {"started": started}

@router.get("/filters")
def filters(
    db: Session = Depends(get_db),
    tree: bool = False,
    filter_key: Annotated[str | None, Query(alias="filterKey", max_length=255)] = None,
    section: str | None = None,
    category: str | None = None,
    folder: Annotated[list[str] | None, Query()] = None,
    brand: str | None = None,
    manager: str | None = None,
    manufacturer: str | None = None,
    country: str | None = None,
    product_type: str | None = Query(None, alias="productType"),
    warehouse: str | None = None,
    barcode: str | None = None,
    material: str | None = None,
    color: str | None = None,
    in_stock_only: bool = Query(True, alias="inStockOnly"),
    exclude_yyy: bool = Query(True, alias="excludeYyy"),
    property: list[str] | None = Query(None),
):
    properties: dict[str, list[str]] = {}
    for item in property or []:
        property_name, separator, value = item.partition(":")
        if separator and property_name.strip() and value.strip():
            properties.setdefault(property_name.strip(), []).append(value.strip())
    data = list_filters(db, {
        "section": section, "category": category, "folder": folder,
        "brand": brand,
        "manager": manager,
        "manufacturer": manufacturer,
        "country": country,
        "product_type": product_type,
        "warehouse": warehouse,
        "barcode": barcode, "material": material, "color": color,
        "in_stock_only": in_stock_only,
        "exclude_yyy": exclude_yyy,
        "properties": properties,
    }, filter_key)

    if tree:
        from app.services.catalog_categories import category_tree
        return {"filters": data, "section_tree": category_tree(db)}
    return data


@router.get("/filters/sections")
def catalog_sections(db: Session = Depends(get_db)):
    from app.services.catalog_categories import category_tree
    return category_tree(db)


@router.get("/filters/folders", response_model=list[str])
def catalog_folders(db: Session = Depends(get_db)):
    return directory_response("filters/folders", lambda: read_dictionary(db, "folders", folder_paths))


@router.get("/catalog-categories/status", dependencies=[Depends(require_admin)])
def category_sync_status(db: Session = Depends(get_db)):
    from app.services.catalog_categories import sync_status
    return sync_status(db)


@router.post("/catalog-categories/sync", dependencies=[Depends(require_heavy_admin)])
def category_sync():
    from app.services.catalog_categories import sync_categories
    result = sync_categories()
    if result["status"] == "busy":
        raise HTTPException(409, "Синхронизация уже выполняется")
    return result


@router.get("/meta", response_model=MetaOut)
def get_meta(db: Session = Depends(get_db)):
    return meta(db)

@router.post("/favorites/{product_id}")
def toggle_favorite(product_id: int, db: Session = Depends(get_db)):
    favorite = db.get(Favorite, product_id)
    if favorite: db.delete(favorite); active = False
    else: db.add(Favorite(product_id=product_id)); active = True
    db.commit(); return {"favorite": active}


@router.get("/warehouses", response_model=list[WarehouseSettingOut])
def warehouses(db: Session = Depends(get_db)):
    return db.query(WarehouseSetting).order_by(WarehouseSetting.code).all()

@router.get("/warehouses/codes")
def warehouse_codes(db: Session = Depends(get_db)):
    codes = [code for code, in db.query(Stock.warehouse).filter(Stock.warehouse.isnot(None)).distinct().order_by(Stock.warehouse).all()]
    return {"codes": codes}

@router.post("/warehouses", response_model=WarehouseSettingOut, dependencies=[Depends(require_admin)])
def create_warehouse(payload: WarehouseSettingIn, db: Session = Depends(get_db)):
    code = payload.code.strip()
    name = payload.name.strip()
    if not code or not name:
        raise HTTPException(400, "Заполните код и имя склада")
    if db.query(WarehouseSetting).filter(WarehouseSetting.code == code).first():
        raise HTTPException(400, "Склад с таким кодом уже добавлен")
    warehouse = WarehouseSetting(code=code, name=name)
    db.add(warehouse)
    db.commit()
    db.refresh(warehouse)
    return warehouse

@router.put("/warehouses/{warehouse_id}", response_model=WarehouseSettingOut, dependencies=[Depends(require_admin)])
def update_warehouse(warehouse_id: int, payload: WarehouseSettingIn, db: Session = Depends(get_db)):
    warehouse = db.get(WarehouseSetting, warehouse_id)
    if not warehouse:
        raise HTTPException(404, "Склад не найден")
    code = payload.code.strip()
    name = payload.name.strip()
    if not code or not name:
        raise HTTPException(400, "Заполните код и имя склада")
    duplicate = db.query(WarehouseSetting).filter(WarehouseSetting.code == code, WarehouseSetting.id != warehouse_id).first()
    if duplicate:
        raise HTTPException(400, "Склад с таким кодом уже добавлен")
    warehouse.code = code
    warehouse.name = name
    db.commit()
    db.refresh(warehouse)
    return warehouse

@router.delete("/warehouses/{warehouse_id}", dependencies=[Depends(require_admin)])
def delete_warehouse(warehouse_id: int, db: Session = Depends(get_db)):
    warehouse = db.get(WarehouseSetting, warehouse_id)
    if not warehouse:
        raise HTTPException(404, "Склад не найден")
    db.delete(warehouse)
    db.commit()
    return {"deleted": True}


@router.get("/product-types", response_model=list[ProductTypeSettingOut])
def product_types(db: Session = Depends(get_db)):
    return db.query(ProductTypeSetting).order_by(ProductTypeSetting.code).all()

@router.get("/product-types/codes")
def product_type_codes(db: Session = Depends(get_db)):
    codes = [code for code, in db.query(Product.product_type).filter(Product.product_type.isnot(None)).distinct().order_by(Product.product_type).all()]
    return {"codes": codes}

@router.post("/product-types", response_model=ProductTypeSettingOut, dependencies=[Depends(require_admin)])
def create_product_type(payload: ProductTypeSettingIn, db: Session = Depends(get_db)):
    code = payload.code.strip()
    name = payload.name.strip()
    if not code or not name:
        raise HTTPException(400, "Заполните код и наименование вида товара")
    if db.query(ProductTypeSetting).filter(ProductTypeSetting.code == code).first():
        raise HTTPException(400, "Вид товара с таким кодом уже добавлен")
    item = ProductTypeSetting(code=code, name=name)
    db.add(item)
    db.commit()
    db.refresh(item)
    return item

@router.put("/product-types/{product_type_id}", response_model=ProductTypeSettingOut, dependencies=[Depends(require_admin)])
def update_product_type(product_type_id: int, payload: ProductTypeSettingIn, db: Session = Depends(get_db)):
    item = db.get(ProductTypeSetting, product_type_id)
    if not item:
        raise HTTPException(404, "Вид товара не найден")
    code = payload.code.strip()
    name = payload.name.strip()
    if not code or not name:
        raise HTTPException(400, "Заполните код и наименование вида товара")
    duplicate = db.query(ProductTypeSetting).filter(ProductTypeSetting.code == code, ProductTypeSetting.id != product_type_id).first()
    if duplicate:
        raise HTTPException(400, "Вид товара с таким кодом уже добавлен")
    item.code = code
    item.name = name
    db.commit()
    db.refresh(item)
    return item

@router.delete("/product-types/{product_type_id}", dependencies=[Depends(require_admin)])
def delete_product_type(product_type_id: int, db: Session = Depends(get_db)):
    item = db.get(ProductTypeSetting, product_type_id)
    if not item:
        raise HTTPException(404, "Вид товара не найден")
    db.delete(item)
    db.commit()
    return {"deleted": True}


def error_notifications_query(db: Session):
    return db.query(Notification).filter(Notification.type.ilike("%error%"))

@router.get("/notifications", response_model=list[NotificationOut])
def notifications(db: Session = Depends(get_db), limit: int = 200):
    return error_notifications_query(db).order_by(Notification.created_at.desc()).limit(limit).all()

@router.get("/notifications/unread-count")
def notifications_unread_count(db: Session = Depends(get_db)):
    return {"count": error_notifications_query(db).filter(Notification.is_read.is_(False)).count()}

@router.post("/notifications/read-all")
def notifications_read_all(db: Session = Depends(get_db)):
    updated = error_notifications_query(db).filter(Notification.is_read.is_(False)).update({Notification.is_read: True}, synchronize_session=False)
    db.commit()
    return {"updated": updated}

@router.post("/notifications/{notification_id}/read")
def notification_read(notification_id: int, db: Session = Depends(get_db)):
    notification = db.get(Notification, notification_id)
    if not notification:
        raise HTTPException(404, "Уведомление не найдено")
    notification.is_read = True
    db.commit()
    return {"ok": True}

@router.get("/logs", response_model=list[ServiceLogOut], dependencies=[Depends(require_admin)])
def logs(db: Session = Depends(get_db)):
    return (
        db.query(ServiceLog)
        .filter(ServiceLog.level == "error")
        .order_by(ServiceLog.created_at.desc(), ServiceLog.id.desc())
        .limit(100)
        .all()
    )

@router.get("/export.csv")
def export_csv(db: Session = Depends(get_db), search: str | None = None):
    add_log(db, "export_csv", f"Экспорт CSV; поиск: {search or ''}")
    db.commit()
    output = StringIO(); writer = csv.writer(output); writer.writerow(["Код", "Артикул", "Название", "Раздел", "Остаток"])
    for p in product_query(db, {"search": search}).all(): writer.writerow([p.code, p.article, p.name, p.section, p.quantity])
    return StreamingResponse(iter([output.getvalue()]), media_type="text/csv", headers={"Content-Disposition": "attachment; filename=products.csv"})


def cleanup_export_jobs() -> None:
    """Удаляет устаревшие задания и временные файлы экспорта."""
    cutoff = time.monotonic() - EXPORT_JOB_TTL_SECONDS
    with export_jobs_lock:
        expired_ids = [job_id for job_id, job in export_jobs.items() if job["created_at"] < cutoff]
        expired_jobs = [export_jobs.pop(job_id) for job_id in expired_ids]
    for job in expired_jobs:
        if job.get("path"):
            Path(job["path"]).unlink(missing_ok=True)


def create_xlsx_export(job_id: str, params: dict, columns: list[str] | None, options: dict | None = None) -> None:
    """Формирует XLSX на диске вне HTTP-запроса."""
    options = options or {}
    path: str | None = None
    started_at = time.monotonic()
    try:
        with SessionLocal() as db:
            if db.get_bind().dialect.name == "postgresql" and (
                options.get("markup_percent") is not None or options.get("stock_warehouse") is not None
            ):
                # Keep the count, filtered IDs and written values on the same snapshot
                # even if an import updates prices or stocks while the job runs.
                db.connection(execution_options={"isolation_level": "REPEATABLE READ"})
            filtered_ids = filtered_product_ids_subquery(db, params)
            if options.get("promotion"):
                filtered_ids = promotion_product_ids(db, filtered_ids, options.get("promotion_type"))
            filtered_ids = restrict_export_product_ids(db, filtered_ids, columns or LEGACY_EXPORT_COLUMNS, options)
            product_count = db.query(func.count()).select_from(filtered_ids).scalar() or 0
            has_photos = bool(columns and "photo" in columns)
            safe_params = {key: value for key, value in params.items() if value not in (None, "", [], {}, False, "all")}
            with export_jobs_lock:
                export_jobs[job_id].update(total=product_count, processed=0, progress=0)
            logger.info("Экспорт %s: начало, товаров=%s, фильтры=%s, фото=%s, RSS=%s МБ", job_id, product_count, safe_params, has_photos, current_rss_mb())
            export_dir = Path(settings.upload_dir) / "xlsx-exports"
            export_dir.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=export_dir, delete=False, suffix=".zip" if options.get("zip_categories") else ".xlsx") as output:
                path = output.name
            processed = write_export_output(db, params, columns, path, job_id, product_count, filtered_ids, options)
            if has_photos:
                # Одно обслуживание после задания вместо обхода каталога для каждой фотографии.
                maintain_export_image_cache_safely(job_id)
            filename = "products.zip" if options.get("zip_categories") else "products.xlsx"
            media_type = "application/zip" if options.get("zip_categories") else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
            gc.collect()
            if processed != product_count:
                logger.error("Экспорт %s: количество не совпало, обработано=%s, ожидалось=%s", job_id, processed, product_count)
                raise RuntimeError(f"Количество строк экспорта изменилось: обработано {processed}, ожидалось {product_count}")
            with export_jobs_lock:
                export_jobs[job_id].update(processed=processed, progress=100)
            logger.info("Экспорт %s завершён: обработано=%s, ожидалось=%s, время=%.1f сек., RSS=%s МБ", job_id, processed, product_count, time.monotonic() - started_at, current_rss_mb())
        with export_jobs_lock:
            export_jobs[job_id].update(status="ready", path=path, filename=filename, media_type=media_type)
    except Exception:
        logger.exception("Ошибка формирования Excel export job_id=%s", job_id)
        if path:
            Path(path).unlink(missing_ok=True)
        with export_jobs_lock:
            export_jobs[job_id].update(status="error", error="Не удалось сформировать Excel")


@router.post("/exports/xlsx", dependencies=[Depends(check_heavy_request_limit)])
def start_xlsx_export(
    search: Annotated[str | None, Query(max_length=255)] = None,
    id: Annotated[int | None, Query(ge=1)] = None,
    name: Annotated[str | None, Query(max_length=512)] = None,
    code: Annotated[str | None, Query(max_length=2000)] = None,
    article: Annotated[str | None, Query(max_length=2000)] = None,
    barcode: Annotated[str | None, Query(max_length=2000)] = None,
    section: Annotated[str | None, Query(max_length=2000)] = None,
    category: Annotated[str | None, Query(max_length=2000)] = None,
    folder: Annotated[list[str] | None, Query()] = None,
    manufacturer: Annotated[str | None, Query(max_length=2000)] = None,
    brand: Annotated[str | None, Query(max_length=2000)] = None,
    manager: Annotated[str | None, Query(max_length=2000)] = None,
    country: Annotated[str | None, Query(max_length=2000)] = None,
    material: Annotated[str | None, Query(max_length=2000)] = None,
    color: Annotated[str | None, Query(max_length=2000)] = None,
    product_type: Annotated[str | None, Query(alias="productType", max_length=2000)] = None,
    warehouse: Annotated[str | None, Query(max_length=2000)] = None,
    availability: Literal["all", "in_stock", "out_of_stock"] = "all",
    in_stock_only: Annotated[bool, Query(alias="inStockOnly")] = True,
    exclude_yyy: Annotated[bool, Query(alias="excludeYyy")] = True,
    only_new: Annotated[bool, Query(alias="onlyNew")] = False,
    quantity_from: Annotated[float | None, Query(alias="quantityFrom")] = None,
    quantity_to: Annotated[float | None, Query(alias="quantityTo")] = None,
    price_from: Annotated[float | None, Query(alias="priceFrom", ge=0)] = None,
    price_to: Annotated[float | None, Query(alias="priceTo", ge=0)] = None,
    property: Annotated[list[str] | None, Query()] = None,
    column: Annotated[list[str] | None, Query()] = None,
    group_categories: bool = False,
    group_folders: bool = False,
    promotion: bool = False,
    promotion_type: Literal["Акция месяца", "Надо продать"] | None = None,
    adjustment: bool = False,
    adjustment_percent: Annotated[float | None, Query(allow_inf_nan=False)] = None,
    order_form: bool = False,
    zip_categories: bool = False,
    markup_percent: Annotated[float | None, Query(allow_inf_nan=False)] = None,
    markup_column: bool = False,
    stock_warehouse: Annotated[list[Annotated[str, Query(min_length=1, max_length=255)]] | None, Query(max_length=100)] = None,
    stock_comparison: Literal["more", "less"] | None = None,
    stock_limit: Annotated[int | None, Query(ge=0, le=2147483647)] = None,
    body: Annotated[CatalogCodeBatch | CatalogExportSelection | None, Body()] = None,
):
    """Запускает длительное формирование Excel и сразу возвращает идентификатор задания."""
    if isinstance(body, CatalogCodeBatch):
        if code is not None:
            raise HTTPException(422, "Передайте коды либо в URL, либо в теле запроса")
        code = body.code
    if quantity_from is not None and quantity_to is not None and quantity_from > quantity_to:
        raise HTTPException(422, "Минимальное количество не может быть больше максимального")
    if price_from is not None and price_to is not None and price_from > price_to:
        raise HTTPException(422, "Минимальная цена не может быть больше максимальной")
    properties: dict[str, list[str]] = {}
    for item in property or []:
        property_name, separator, value = item.partition(":")
        if not separator or not property_name.strip() or not value.strip():
            raise HTTPException(422, "Свойство должно иметь формат «Название:Значение»")
        properties.setdefault(property_name.strip(), []).append(value.strip())
    params = {
        "search": search, "id": id, "name": name, "code": code, "article": article,
        "barcode": barcode, "section": section, "category": category, "folder": folder, "manufacturer": manufacturer, "brand": brand,
        "manager": manager, "country": country, "material": material, "color": color,
        "product_type": product_type, "warehouse": warehouse, "availability": availability,
        "in_stock_only": in_stock_only, "exclude_yyy": exclude_yyy, "only_new": only_new,
        "quantity_from": quantity_from, "quantity_to": quantity_to,
        "price_from": price_from, "price_to": price_to, "properties": properties,
    }
    if isinstance(body, CatalogExportSelection):
        params = {"product_ids": body.product_ids}
    columns = list(dict.fromkeys(column)) if column else None
    stock_filter = (stock_warehouse, stock_comparison, stock_limit)
    if any(value is not None for value in stock_filter) and any(value is None for value in stock_filter):
        raise HTTPException(422, "Укажите склад, условие и количество для фильтра по остаткам")
    options = dict(group_categories=group_categories, group_folders=group_folders,
                   promotion=promotion, promotion_type=promotion_type, adjustment=adjustment,
                   adjustment_percent=adjustment_percent, order_form=order_form, zip_categories=zip_categories,
                   markup_percent=markup_percent, markup_column=markup_column, stock_warehouse=stock_warehouse,
                   stock_comparison=stock_comparison, stock_limit=stock_limit)
    try:
        form_price(columns or LEGACY_EXPORT_COLUMNS, options)
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    cleanup_export_jobs()
    job_id = uuid.uuid4().hex
    with export_jobs_lock:
        export_jobs[job_id] = {"status": "processing", "created_at": time.monotonic(), "path": None, "error": None, "processed": 0, "total": None, "progress": 0}
    export_executor.submit(create_xlsx_export, job_id, params, columns, options)
    return {"job_id": job_id, "status": "processing"}


@router.get("/exports/xlsx/{job_id}")
def xlsx_export_status(job_id: str):
    """Возвращает состояние фонового экспорта."""
    cleanup_export_jobs()
    with export_jobs_lock:
        job = export_jobs.get(job_id)
        if not job:
            raise HTTPException(404, "Задание экспорта не найдено или устарело")
        size = Path(job["path"]).stat().st_size if job["status"] == "ready" and job["path"] else None
        return {
            "status": job["status"],
            "error": job["error"],
            "size": size,
            "filename": job.get("filename"),
            "media_type": job.get("media_type"),
            "processed": job.get("processed", 0),
            "total": job.get("total"),
            "progress": job.get("progress", 0),
        }


@router.get("/exports/xlsx/{job_id}/download")
def download_xlsx_export(job_id: str):
    """Отдаёт уже сформированный файл без длительного ожидания в прокси."""
    with export_jobs_lock:
        job = export_jobs.get(job_id)
        if not job:
            raise HTTPException(404, "Задание экспорта не найдено или устарело")
        if job["status"] != "ready" or not job["path"]:
            raise HTTPException(409, "Файл Excel ещё не готов")
        path = job["path"]
    return FileResponse(
        path,
        media_type=job.get("media_type") or "application/octet-stream",
        filename=job.get("filename") or "products.xlsx",
    )


@router.get("/exports/xlsx/{job_id}/chunk")
def download_xlsx_export_chunk(job_id: str, offset: Annotated[int, Query(ge=0)] = 0):
    """Отдаёт небольшой фрагмент файла, чтобы внешний прокси не ожидал всю выгрузку целиком."""
    with export_jobs_lock:
        job = export_jobs.get(job_id)
        if not job:
            raise HTTPException(404, "Задание экспорта не найдено или устарело")
        if job["status"] != "ready" or not job["path"]:
            raise HTTPException(409, "Файл Excel ещё не готов")
        path = Path(job["path"])
    file_size = path.stat().st_size
    if offset >= file_size:
        raise HTTPException(416, "Смещение находится за пределами файла")
    with path.open("rb") as source:
        source.seek(offset)
        content = source.read(EXPORT_DOWNLOAD_CHUNK_SIZE)
    return Response(
        content,
        media_type="application/octet-stream",
        headers={
            "X-File-Size": str(file_size),
            "X-Next-Offset": str(offset + len(content)),
        },
    )


@router.get("/export.xlsx")
def export_xlsx(db: Session = Depends(get_db), search: str | None = None, section: str | None = None, category: str | None = None, folder: Annotated[list[str] | None, Query()] = None, manufacturer: str | None = None, brand: str | None = None, manager: str | None = None, country: str | None = None, material: str | None = None, color: str | None = None, in_stock: str | None = None, price_min: str | None = None, price_max: str | None = None, stock_min: str | None = None, stock_max: str | None = None, warehouse: str | None = None, product_type: str | None = None, exclude_yyy: bool = Query(True, alias="excludeYyy"), column: Annotated[list[str] | None, Query()] = None):
    params = locals(); params.pop("db"); columns = params.pop("column")
    add_log(db, "export_xlsx", f"Экспорт Excel; поиск: {search or ''}")
    db.commit()
    wb = build_export_workbook(db, params, columns)
    stream = BytesIO(); wb.save(stream); stream.seek(0)
    return StreamingResponse(stream, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", headers={"Content-Disposition": "attachment; filename=products.xlsx"})


EXPORT_MAIN_COLUMNS = {
    "purchase_price": "Закупочная цена",
    "code": "Код",
    "article": "Артикул",
    "photo": "Фото",
    "image_url": "Ссылка на фото",
    "site_url": "Ссылка на сайт",
    "name": "Наименование",
    "section": "Раздел",
    "product_type": "Вид товара",
    "manufacturer": "Производитель",
    "manager": "Менеджер",
    "marking_code": "Код маркировки",
    "material": "Материал",
    "certificate": "Сертификат",
    "barcodes": "Штрихкоды",
}
LEGACY_EXPORT_COLUMNS = ["code", "article", "name", "section", "quantity"]
EXPORT_LEADING_COLUMNS = ("photo", "code", "article", "name", "section")
EXPORT_FIXED_WIDTHS = {
    "image_url": 45,
    "site_url": 45,
    "name": 50,
    "section": 12,
    "manufacturer": 20,
    "manager": 12,
    "material": 12,
    "barcodes": 17,
}
EXPORT_VALUE_WIDTH_COLUMNS = {"code", "certificate", "product_type"}


def normalize_export_property_key(value: str | None) -> str:
    """Нормализует название свойства для устойчивого поиска значений при экспорте."""
    return "".join(character for character in (value or "").casefold() if character.isalnum())


def normalize_image_url(url: str) -> str:
    """Кодирует пробелы и кириллицу в путях изображений из XML."""
    parts = urlsplit(url.strip())
    if parts.scheme not in {"http", "https"} or not parts.netloc:
        raise ValueError("Некорректный URL изображения")
    return urlunsplit((
        parts.scheme,
        parts.netloc.encode("idna").decode("ascii"),
        quote(parts.path, safe="/%:@"),
        quote(parts.query, safe="=&%:@/?"),
        "",
    ))


def export_image_cache_path(url: str) -> Path:
    normalized_url = normalize_image_url(url)
    return Path(settings.upload_dir) / "export-image-cache" / f"{hashlib.sha256(normalized_url.encode()).hexdigest()}.jpg"


def download_export_image(url: str) -> BytesIO | None:
    """Возвращает миниатюру из кэша либо загружает и сохраняет её."""
    try:
        normalized_url = normalize_image_url(url)
        cache_path = export_image_cache_path(normalized_url)
        cache_dir = cache_path.parent
        try:
            return BytesIO(cache_path.read_bytes())
        except OSError:
            pass
        request = UrlRequest(normalized_url, headers={
            "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
            "Referer": "https://volgorost.ru/",
            "User-Agent": "Mozilla/5.0 (compatible; VRCatalog Excel Export)",
        })
        with urlopen(request, timeout=3) as response:
            content = response.read(10 * 1024 * 1024 + 1)
        if len(content) > 10 * 1024 * 1024:
            return None
        source = BytesIO(content)
        with PillowImage.open(source) as image:
            image.thumbnail((100, 100))
            prepared = BytesIO()
            # JPEG значительно компактнее PNG для фотографий товаров. Это уменьшает
            # память при создании книги и итоговый размер выгрузки.
            image.convert("RGB").save(prepared, format="JPEG", quality=70, optimize=True)
    except (OSError, ValueError, PillowImage.DecompressionBombError):
        return None

    temporary_cache_path = None
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=cache_dir, suffix=".tmp", delete=False) as temporary:
            temporary_cache_path = Path(temporary.name)
            temporary.write(prepared.getbuffer())
        temporary_cache_path.replace(cache_path)
    except OSError:
        logger.debug("Не удалось сохранить миниатюру в кэш", exc_info=True)
    finally:
        if temporary_cache_path is not None:
            with suppress(OSError):
                temporary_cache_path.unlink(missing_ok=True)
    prepared.seek(0)
    return prepared


def download_export_images(
    urls: list[str],
    image_loader: Callable[[str], BytesIO | None],
    *,
    max_workers: int = 24,
    timeout: float = 15,
) -> dict[str, bytes]:
    """Параллельно загружает уникальные фото с заданными лимитами."""
    unique_urls = list(dict.fromkeys(urls))
    if not unique_urls:
        return {}
    executor = ThreadPoolExecutor(max_workers=min(max_workers, len(unique_urls)))
    futures = {executor.submit(image_loader, url): url for url in unique_urls}
    completed, pending = wait(futures, timeout=timeout)
    images: dict[str, bytes] = {}
    for future in completed:
        try:
            stream = future.result()
        except Exception:
            stream = None
        if stream:
            images[futures[future]] = stream.getvalue()
    for future in pending:
        future.cancel()
    executor.shutdown(wait=False, cancel_futures=True)
    return images


def current_rss_mb() -> float | str:
    """Возвращает текущий RSS процесса в Linux без дополнительных зависимостей."""
    try:
        status = Path("/proc/self/status").read_text()
        rss_kb = int(next(line.split()[1] for line in status.splitlines() if line.startswith("VmRSS:")))
        return round(rss_kb / 1024, 1)
    except (OSError, StopIteration, ValueError):
        return "н/д"


def export_photo_placeholder(path: Path) -> None:
    with PillowImage.new("RGB", (70, 70), "#F0F2F4") as image:
        draw = ImageDraw.Draw(image)
        draw.rectangle((14, 17, 55, 52), outline="#788692", width=2)
        draw.ellipse((23, 23, 30, 30), fill="#788692")
        draw.line(((16, 46), (29, 34), (37, 41), (45, 32), (54, 43)), fill="#788692", width=2)
        image.save(path, format="PNG")


def insert_export_thumbnail(worksheet, row: int, column: int, content: bytes | None, directory: Path) -> None:
    path = directory / "no-photo.png"
    dimensions = (70, 70)
    description = "Фото недоступно"
    if content:
        try:
            with PillowImage.open(BytesIO(content)) as thumbnail:
                image_dimensions = thumbnail.size
                thumbnail.verify()
        except (OSError, ValueError, PillowImage.DecompressionBombError):
            pass
        else:
            dimensions = image_dimensions
            thumbnail_path = directory / f"{hashlib.sha256(content).hexdigest()}.jpg"
            if not thumbnail_path.exists():
                thumbnail_path.write_bytes(content)
            path = thumbnail_path
            description = "Фото товара"

    width, height = dimensions
    scale = min(1, 70 / max(width, height))
    worksheet.set_row(row, 60)
    worksheet.insert_image(row, column, str(path), {
        "x_scale": scale, "y_scale": scale,
        "x_offset": max(2, round((98 - width * scale) / 2)),
        "y_offset": max(2, round((80 - height * scale) / 2)),
        "object_position": 1,
        "description": description,
    })


def write_export_output(db, params, columns, path, job_id, total, filtered_ids, options):
    if not any(options.get(key) for key in ("group_categories", "group_folders", "zip_categories")):
        return write_export_workbook_streaming(db, params, columns, path, job_id, total, filtered_ids, options=options)
    with export_plan(db, filtered_ids, options, Path(path).parent) as plan:
        if not options.get("zip_categories"):
            return write_export_workbook_streaming(db, params, columns, path, job_id, total, filtered_ids,
                                                   options=options, batches=plan.batches())
        processed = 0
        used_names = set()
        with ZipFile(path, "w", compression=ZIP_STORED, allowZip64=True) as archive:
            with tempfile.TemporaryDirectory(dir=Path(path).parent) as temp:
                for category, section, count in plan.sections():
                    output = str(Path(temp) / "category.xlsx")
                    processed += write_export_workbook_streaming(
                        db, params, columns, output, job_id, total, filtered_ids,
                        options=options, batches=plan.batches((category, section)), progress_offset=processed)
                    archive.write(output, archive_name(section, used_names))
                    Path(output).unlink()
        return processed


def write_export_workbook_streaming(
    db: Session,
    params: dict,
    columns: list[str] | None,
    path: str,
    job_id: str,
    total: int,
    filtered_ids=None,
    *, options=None, batches=None, progress_offset=0,
) -> int:
    """Пишет большой XLSX на диск пакетами, не удерживая строки каталога в памяти."""
    options = options or {}
    selected_columns = list(dict.fromkeys(columns or LEGACY_EXPORT_COLUMNS))
    selected_price = form_price(selected_columns, options)
    selected_columns = form_columns(selected_columns, options)
    warehouse_names = {item.code: item.name for item in db.query(WarehouseSetting).all()}
    product_type_names = {item.code: item.name for item in db.query(ProductTypeSetting).all()}
    selected_columns = [
        *(column for column in EXPORT_LEADING_COLUMNS if column in selected_columns),
        *(column for column in selected_columns if column not in EXPORT_LEADING_COLUMNS),
    ]
    headers = [
        FORM_HEADERS[column] if column in FORM_HEADERS
        else EXPORT_MAIN_COLUMNS[column] if column in EXPORT_MAIN_COLUMNS
        else "Остаток" if column == "quantity"
        else column.removeprefix("price:") if column.startswith("price:")
        else warehouse_names[column.removeprefix("stock:")]
        for column in selected_columns
    ]
    needs_photos = "photo" in selected_columns
    needs_prices = bool(selected_price) or any(column.startswith("price:") or column == "purchase_price" for column in selected_columns)
    needs_stocks = any(column.startswith("stock:") for column in selected_columns)
    needs_properties = any(column in {"manager", "marking_code"} for column in selected_columns)
    needs_barcodes = "barcodes" in selected_columns
    relation_options = []
    if needs_photos:
        relation_options.append(selectinload(Product.images))
    if needs_prices:
        relation_options.append(selectinload(Product.prices))
    if needs_stocks:
        relation_options.append(selectinload(Product.stocks))
    if needs_properties:
        relation_options.append(selectinload(Product.properties))
    if needs_barcodes:
        relation_options.append(selectinload(Product.barcodes))

    export_dir = Path(path).parent
    workbook = xlsxwriter.Workbook(path, {"constant_memory": True, "tmpdir": str(export_dir), "use_zip64": True, "strings_to_formulas": False})
    border = 1
    header_format = workbook.add_format({
        "bold": True, "bg_color": "#E7E9EC", "border": border,
        "align": "center", "valign": "vcenter", "text_wrap": True,
    })
    text_format = workbook.add_format({"border": border, "valign": "vcenter", "text_wrap": True})
    text_alt_format = workbook.add_format({"border": border, "valign": "vcenter", "text_wrap": True, "bg_color": "#F7F7F7"})
    link_format = workbook.add_format({"border": border, "valign": "vcenter", "text_wrap": True, "font_color": "#0563C1", "underline": 1})
    link_alt_format = workbook.add_format({"border": border, "valign": "vcenter", "text_wrap": True, "font_color": "#0563C1", "underline": 1, "bg_color": "#F7F7F7"})
    center_format = workbook.add_format({"border": border, "align": "center", "valign": "vcenter", "text_wrap": True})
    center_alt_format = workbook.add_format({"border": border, "align": "center", "valign": "vcenter", "text_wrap": True, "bg_color": "#F7F7F7"})
    price_format = workbook.add_format({"border": border, "align": "right", "valign": "vcenter", "num_format": "# ##0.00"})
    price_alt_format = workbook.add_format({"border": border, "align": "right", "valign": "vcenter", "num_format": "# ##0.00", "bg_color": "#F7F7F7"})
    markup_format = workbook.add_format({"num_format": "0.00%", "border": 1, "valign": "vcenter", "align": "right"})
    markup_alt_format = workbook.add_format({"num_format": "0.00%", "border": 1, "valign": "vcenter", "align": "right", "bg_color": "#F7F7F7"})
    number_format = workbook.add_format({"border": border, "align": "right", "valign": "vcenter", "num_format": "# ##0"})
    number_alt_format = workbook.add_format({"border": border, "align": "right", "valign": "vcenter", "num_format": "# ##0", "bg_color": "#F7F7F7"})
    category_format = workbook.add_format({"bold": True, "bg_color": "#C5F0EF", "border": 1})
    section_format = workbook.add_format({"bold": True, "bg_color": "#E7E9EC", "border": 1})
    folder_format = workbook.add_format({"bold": True, "font_color": "#164C80", "border": 1})
    promo_format = workbook.add_format({"bg_color": "#FFF59D", "num_format": "# ##0.00", "border": 1})
    order_format = workbook.add_format({"bg_color": "#D9EAFB", "num_format": "0.###", "border": 1})
    previous_group = ()
    grouped = options.get("group_categories") or options.get("group_folders")
    column_widths = {
        "photo": 14, "image_url": 45, "site_url": 45, "code": 16, "article": 20, "name": 55, "section": 30,
        "product_type": 25, "manufacturer": 24, "manager": 20, "marking_code": 20,
        "material": 22, "certificate": 22, "barcodes": 22, "quantity": 14,
    }
    def add_product_sheet(number: int):
        name = "Товары" if number == 1 else f"Товары {number}"
        sheet = workbook.add_worksheet(name)
        for column_index, header in enumerate(headers):
            column = selected_columns[column_index]
            width = 16 if column.startswith("price:") else 14 if column.startswith("stock:") else column_widths.get(column, 24)
            sheet.write(0, column_index, header, header_format)
            sheet.set_column(column_index, column_index, width)
        sheet.set_row(0, 32)
        sheet.freeze_panes(1, 0)
        return sheet

    worksheet = add_product_sheet(1)
    sheet_number = 1
    photo_column = selected_columns.index("photo") if needs_photos else None
    link_columns = sum(column in {"image_url", "site_url"} for column in selected_columns)
    sheet_row_limit = min(EXPORT_PHOTO_ROWS_PER_SHEET if needs_photos else 1048575,
                          MAX_SHEET_HYPERLINKS // link_columns if link_columns else 1048575)
    row_index = 1
    processed = 0
    last_id = 0
    batch_number = 0
    if filtered_ids is None:
        filtered_ids = filtered_product_ids_subquery(db, params)
    thumbnail_spool = None
    try:
        if photo_column is not None:
            thumbnail_spool = tempfile.TemporaryDirectory(dir=export_dir)
            thumbnail_dir = Path(thumbnail_spool.name)
            export_photo_placeholder(thumbnail_dir / "no-photo.png")
        while True:
            metadata = {}
            if batches is not None:
                batch = next(batches, [])
                batch_ids = [row[0] for row in batch]
                metadata = {row[0]: row[1:] for row in batch}
            else:
                batch_ids = [product_id for product_id, in (
                    db.query(filtered_ids.c.product_id).filter(filtered_ids.c.product_id > last_id)
                    .order_by(filtered_ids.c.product_id).limit(EXPORT_PRODUCT_BATCH_SIZE).all())]
            if not batch_ids:
                break
            query = db.query(Product).filter(Product.id.in_(batch_ids))
            if relation_options:
                query = query.options(*relation_options)
            products = query.all()
            product_order = {product_id: index for index, product_id in enumerate(batch_ids)}
            products.sort(key=lambda product: product_order[product.id])
            image_links = primary_image_links(db, [product.id for product in products]) if "image_url" in selected_columns else {}
            batch_number += 1
            logger.info(
                "Экспорт %s: пакет=%s, min_id=%s, max_id=%s, batch_size=%s, processed=%s, total=%s, RSS=%s МБ",
                job_id, batch_number, batch_ids[0], batch_ids[-1], len(batch_ids), processed, total, current_rss_mb(),
            )
            if photo_column is not None:
                photo_urls = [product.images[0].image_url for product in products if product.images]
                photos = download_export_images(photo_urls, download_export_image, max_workers=32)
                missing_urls = [url for url in photo_urls if url not in photos]
                if missing_urls:
                    photos.update(download_export_images(missing_urls, download_export_image, max_workers=8))
            for product in products:
                group = []
                if grouped:
                    category, section, folders = metadata[product.id]
                    if options.get("group_categories"):
                        group.extend([("category", category), ("section", section)])
                    if options.get("group_folders"):
                        group.extend(("folder", name) for name in folders)
                group = tuple(group)
                common = 0
                for old, new in zip(previous_group, group):
                    if old != new:
                        break
                    common += 1
                if row_index + len(group) - common > sheet_row_limit:
                    if not grouped:
                        worksheet.autofilter(0, 0, row_index - 1, len(selected_columns) - 1)
                    sheet_number += 1
                    worksheet = add_product_sheet(sheet_number)
                    row_index = 1
                    common = 0
                for kind, title in group[common:]:
                    fmt = category_format if kind == "category" else section_format if kind == "section" else folder_format
                    if len(selected_columns) > 1:
                        worksheet.merge_range(row_index, 0, row_index, len(selected_columns) - 1, title, fmt)
                    else:
                        worksheet.write_string(row_index, 0, title, fmt)
                    worksheet.set_row(row_index, 24)
                    row_index += 1
                previous_group = group
                properties = {}
                for item in (product.properties if needs_properties else ()):
                    value = (item.value or "").strip()
                    for key in (item.name, item.property_code):
                        normalized_key = normalize_export_property_key(key)
                        if normalized_key and value:
                            properties.setdefault(normalized_key, value)
                prices = export_prices(product.prices) if needs_prices else {}
                stocks = export_stocks(product.stocks) if needs_stocks else {}
                values = {
                    "code": product.code, "article": product.article or "", "photo": "",
                    "image_url": image_links.get(product.id, ""),
                    "site_url": product_site_link(product.code) if "site_url" in selected_columns else "",
                    "name": product.name, "section": product.section or "",
                    "product_type": product_type_names.get(product.product_type, product.product_type or ""),
                    "manufacturer": product.manufacturer or "", "manager": product.manager or properties.get("менеджер", ""),
                    "marking_code": properties.get("кодмаркировки", "") or properties.get("markingcode", ""),
                    "material": product.material or "", "certificate": product.certificate or "",
                    "barcodes": ", ".join(item.value for item in product.barcodes) if needs_barcodes else "", "quantity": product.quantity,
                }
                if "purchase_price" in selected_columns:
                    values["purchase_price"] = prices.get(PURCHASE_PRICE_TYPE)
                if selected_price:
                    values["price:" + selected_price] = prices.get(selected_price)
                    values.update(promo_price=prices.get(selected_price), old_price=prices.get(PRICE_PAIRS[selected_price]),
                                  order_quantity=None, order_total=None)
                if options.get("markup_column"):
                    values["markup_value"] = markup_ratio(prices.get(PURCHASE_PRICE_TYPE), prices.get(selected_price))
                if options.get("adjustment"):
                    values["adjusted_price"] = adjusted_price(prices.get(selected_price), options["adjustment_percent"])
                for column_index, column in enumerate(selected_columns):
                    value = values.get(column, prices.get(column.removeprefix("price:"), 0) if column.startswith("price:") else stocks.get(column.removeprefix("stock:"), 0))
                    alternate = row_index % 2 == 0
                    if column.startswith("price:") or column == "purchase_price":
                        cell_format = price_alt_format if alternate else price_format
                    elif column == "markup_value":
                        cell_format = markup_alt_format if alternate else markup_format
                    elif column == "quantity" or column.startswith("stock:"):
                        cell_format = number_alt_format if alternate else number_format
                    elif column in {"photo", "code", "article"}:
                        cell_format = center_alt_format if alternate else center_format
                    else:
                        cell_format = text_alt_format if alternate else text_format
                    if column == "order_total":
                        price_column = "promo_price" if options.get("promotion") else "price:" + selected_price
                        price_cell = f"{get_column_letter(selected_columns.index(price_column) + 1)}{row_index + 1}"
                        quantity_cell = f"{get_column_letter(selected_columns.index('order_quantity') + 1)}{row_index + 1}"
                        worksheet.write_formula(row_index, column_index,
                                                f'=IF(OR({price_cell}="",{quantity_cell}=""),"",{price_cell}*{quantity_cell})', price_format, '')
                        continue
                    if column == "order_quantity":
                        worksheet.write_blank(row_index, column_index, None, order_format)
                        continue
                    if column in {"promo_price", "old_price", "adjusted_price"}:
                        cell_format = promo_format if column == "promo_price" else price_format
                    if column in {"image_url", "site_url"} and value:
                        if len(value) <= 2079:
                            worksheet.write_url(row_index, column_index, value, link_alt_format if alternate else link_format, string=EXPORT_MAIN_COLUMNS[column])
                        else:
                            worksheet.write_string(row_index, column_index, value, cell_format)
                    else:
                        worksheet.write(row_index, column_index, value, cell_format)
                if photo_column is not None:
                    photo_url = product.images[0].image_url if product.images else None
                    insert_export_thumbnail(worksheet, row_index, photo_column, photos.get(photo_url), thumbnail_dir)
                row_index += 1
            last_id = batch_ids[-1]
            processed += len(products)
            with export_jobs_lock:
                job = export_jobs.get(job_id)
                if job:
                    job.update(
                        processed=progress_offset + processed,
                        progress=round((progress_offset + processed) * 100 / total) if total else 100,
                    )
            del products
            db.expire_all()
            gc.collect()
    finally:
        if row_index > 1 and selected_columns and not grouped:
            worksheet.autofilter(0, 0, row_index - 1, len(selected_columns) - 1)
        try:
            workbook.close()
        finally:
            if thumbnail_spool is not None:
                thumbnail_spool.cleanup()
        del worksheet, workbook
        gc.collect()
    return processed


def build_export_workbook(
    db: Session,
    params: dict,
    columns: list[str] | None,
    image_loader: Callable[[str], BytesIO | None] = download_export_image,
    offset: int = 0,
    limit: int | None = None,
    apply_formatting: bool = True,
) -> Workbook:
    selected_columns = columns or LEGACY_EXPORT_COLUMNS
    warehouse_names = {item.code: item.name for item in db.query(WarehouseSetting).all()}
    product_type_names = {item.code: item.name for item in db.query(ProductTypeSetting).all()}
    allowed_columns = set(EXPORT_MAIN_COLUMNS) | {"quantity"}
    allowed_columns.update(f"price:{name}" for name in ("ЦенаОптовая", "ЦенаКорпоративная", "ЦенаРозничная"))
    allowed_columns.update(f"stock:{code}" for code in warehouse_names)
    unknown_columns = set(selected_columns) - allowed_columns
    if unknown_columns:
        raise HTTPException(422, f"Неизвестные колонки экспорта: {', '.join(sorted(unknown_columns))}")

    # Основные поля сохраняют одинаковый порядок независимо от порядка выбора пользователя.
    selected_columns = [
        *(column for column in EXPORT_LEADING_COLUMNS if column in selected_columns),
        *(column for column in selected_columns if column not in EXPORT_LEADING_COLUMNS),
    ]

    headers = []
    for column in selected_columns:
        if column in EXPORT_MAIN_COLUMNS:
            headers.append(EXPORT_MAIN_COLUMNS[column])
        elif column == "quantity":
            headers.append("Остаток")
        elif column.startswith("price:"):
            headers.append(column.removeprefix("price:"))
        else:
            headers.append(warehouse_names[column.removeprefix("stock:")])

    needs_prices = any(column.startswith("price:") or column == "purchase_price" for column in selected_columns)
    needs_stocks = any(column.startswith("stock:") for column in selected_columns)
    needs_properties = any(column in {"manager", "marking_code"} for column in selected_columns)
    needs_barcodes = "barcodes" in selected_columns
    relation_options = []
    if "photo" in selected_columns:
        relation_options.append(selectinload(Product.images))
    if needs_prices:
        relation_options.append(selectinload(Product.prices))
    if needs_stocks:
        relation_options.append(selectinload(Product.stocks))
    if needs_properties:
        relation_options.append(selectinload(Product.properties))
    if needs_barcodes:
        relation_options.append(selectinload(Product.barcodes))
    products_query = catalog_product_query(db, params, eager_load=False).distinct().order_by(Product.id)
    if relation_options:
        products_query = products_query.options(*relation_options)
    if offset:
        products_query = products_query.offset(offset)
    if limit is not None:
        products_query = products_query.limit(limit)
    products = products_query.all()
    workbook = Workbook()
    worksheet = workbook.active
    worksheet.append(headers)
    photo_column = selected_columns.index("photo") + 1 if "photo" in selected_columns else None
    if photo_column:
        worksheet.column_dimensions[get_column_letter(photo_column)].width = 16

    # Фото загружаются небольшими пакетами. Раньше все изображения каталога
    # одновременно хранились в памяти, из-за чего backend мог быть завершён OOM-killer.
    batch_size = 200 if photo_column and not apply_formatting else 100 if photo_column else max(1, len(products))
    embedded_photo_count = 0
    link_columns = sum(column in {"image_url", "site_url"} for column in selected_columns)
    sheet_row_limit = MAX_SHEET_HYPERLINKS // (link_columns + bool(photo_column)) if link_columns else 1048575
    for batch_start in range(0, len(products), batch_size):
        product_batch = products[batch_start:batch_start + batch_size]
        remaining_photo_slots = max(0, MAX_EMBEDDED_EXPORT_IMAGES - embedded_photo_count)
        photo_products = [product for product in product_batch if product.images][:remaining_photo_slots] if photo_column else []
        image_links = primary_image_links(db, [product.id for product in product_batch]) if "image_url" in selected_columns else {}
        downloaded_images = download_export_images(
            [product.images[0].image_url for product in photo_products],
            image_loader,
            max_workers=64 if not apply_formatting else 24,
            timeout=30 if not apply_formatting else 15,
        ) if photo_column else {}
        for product in product_batch:
            if worksheet.max_row > sheet_row_limit:
                worksheet = workbook.create_sheet(f"Товары {len(workbook.worksheets) + 1}")
                worksheet.append(headers)
                if photo_column:
                    worksheet.column_dimensions[get_column_letter(photo_column)].width = 16
            photo_url = product.images[0].image_url if photo_column and product.images else ""
            image_content = downloaded_images.get(photo_url)
            properties: dict[str, str] = {}
            for item in (product.properties if needs_properties else ()):
                value = (item.value or "").strip()
                for key in (item.name, item.property_code):
                    normalized_key = normalize_export_property_key(key)
                    if normalized_key and value:
                        properties.setdefault(normalized_key, value)
            prices = export_prices(product.prices) if needs_prices else {}
            stocks = export_stocks(product.stocks) if needs_stocks else {}
            main_values = {
                "code": product.code,
                "article": product.article or "",
                "photo": "" if image_content or not photo_url else "Открыть фото",
                "image_url": image_links.get(product.id, ""),
                "site_url": product_site_link(product.code) if "site_url" in selected_columns else "",
                "name": product.name,
                "section": product.section or "",
                "product_type": product_type_names.get(product.product_type, product.product_type or ""),
                "manufacturer": product.manufacturer or "",
                "manager": product.manager or properties.get("менеджер", ""),
                "marking_code": properties.get("кодмаркировки", "") or properties.get("markingcode", ""),
                "material": product.material or "",
                "certificate": product.certificate or "",
                "barcodes": ", ".join(item.value for item in product.barcodes) if needs_barcodes else "",
                "quantity": product.quantity,
            }
            if "purchase_price" in selected_columns:
                main_values["purchase_price"] = prices.get(PURCHASE_PRICE_TYPE)
            row = []
            for column in selected_columns:
                if column in main_values:
                    row.append(main_values[column])
                elif column.startswith("price:"):
                    row.append(prices.get(column.removeprefix("price:"), 0))
                else:
                    row.append(stocks.get(column.removeprefix("stock:"), 0))
            worksheet.append(row)
            for index, column in enumerate(selected_columns, start=1):
                if column in {"image_url", "site_url"} and main_values[column] and len(main_values[column]) <= 2079:
                    link_cell = worksheet.cell(row=worksheet.max_row, column=index)
                    link_cell.value = EXPORT_MAIN_COLUMNS[column]
                    link_cell.hyperlink = main_values[column]
                    link_cell.style = "Hyperlink"
            if photo_column and photo_url and not image_content:
                photo_cell = worksheet.cell(row=worksheet.max_row, column=photo_column)
                photo_cell.hyperlink = photo_url
                photo_cell.style = "Hyperlink"
            if image_content:
                if embedded_photo_count < MAX_EMBEDDED_EXPORT_IMAGES:
                    try:
                        image = ExcelImage(BytesIO(image_content))
                        image.width = 100
                        image.height = 100
                        # Ячейка шириной 16 символов занимает около 117 px, а высотой 82,5 pt — 110 px.
                        # Небольшие смещения помещают фотографию по центру, а не у верхней левой границы.
                        image.anchor = OneCellAnchor(
                            _from=AnchorMarker(
                                col=photo_column - 1,
                                row=worksheet.max_row - 1,
                                colOff=pixels_to_EMU(8),
                                rowOff=pixels_to_EMU(5),
                            ),
                            ext=XDRPositiveSize2D(
                                cx=pixels_to_EMU(image.width),
                                cy=pixels_to_EMU(image.height),
                            ),
                        )
                        worksheet.add_image(image)
                        worksheet.row_dimensions[worksheet.max_row].height = 82.5
                        embedded_photo_count += 1
                    except (OSError, ValueError):
                        # Повреждённое или неподдерживаемое изображение не должно прерывать весь экспорт.
                        pass

    for worksheet in workbook.worksheets:
        for column_index, column in enumerate(selected_columns, start=1):
            column_letter = get_column_letter(column_index)
            if column == "photo":
                continue
            if column in EXPORT_FIXED_WIDTHS:
                width = EXPORT_FIXED_WIDTHS[column]
            elif column in EXPORT_VALUE_WIDTH_COLUMNS and apply_formatting:
                value_lengths = (len(str(cell.value or "")) for cell in worksheet[column_letter][1:])
                width = max(len(headers[column_index - 1]), *value_lengths) + 2
            else:
                width = len(headers[column_index - 1]) + 2
            worksheet.column_dimensions[column_letter].width = width

            if column in EXPORT_FIXED_WIDTHS and apply_formatting:
                for cell in worksheet[column_letter]:
                    alignment = copy(cell.alignment)
                    alignment.wrap_text = True
                    cell.alignment = alignment

        # Вертикальное выравнивание применяется ко всей таблице, включая заголовки,
        # обычные значения и ячейки с переносом строк.
        if apply_formatting:
            for row in worksheet.iter_rows():
                for cell in row:
                    alignment = copy(cell.alignment)
                    alignment.vertical = "center"
                    cell.alignment = alignment
    return workbook
