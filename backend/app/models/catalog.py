from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import Decimal
from sqlalchemy import Boolean, CheckConstraint, Date, DateTime, Float, ForeignKey, Index, Integer, JSON, Numeric, String, Text, UniqueConstraint, func, text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.session import Base


class ImportRun(Base):
    __tablename__ = "import_runs"

    id: Mapped[int] = mapped_column(primary_key=True)
    filename: Mapped[str] = mapped_column(String(255))
    status: Mapped[str] = mapped_column(String(32), default="running")
    imported_count: Mapped[int] = mapped_column(Integer, default=0)
    errors: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime)


class Product(Base):
    __tablename__ = "products"
    __table_args__ = (
        # Составной индекс ускоряет двухэтапный подбор по категории и виду товара.
        Index("ix_products_section_product_type", "section", "product_type"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[str] = mapped_column(String(128), index=True, unique=True)
    name: Mapped[str] = mapped_column(String(512), index=True)
    article: Mapped[str | None] = mapped_column(String(255), index=True)
    section: Mapped[str | None] = mapped_column(String(255), index=True)
    category_id: Mapped[int | None] = mapped_column(ForeignKey("catalog_categories.id"), index=True)
    category1: Mapped[str | None] = mapped_column(String(255))
    product_type: Mapped[str | None] = mapped_column(String(255), index=True)
    description: Mapped[str | None] = mapped_column(Text)
    quantity: Mapped[float] = mapped_column(Float, default=0)
    manufacturer: Mapped[str | None] = mapped_column(String(255), index=True)
    brand: Mapped[str | None] = mapped_column(String(255), index=True)
    manager: Mapped[str | None] = mapped_column(String(255), index=True)
    country: Mapped[str | None] = mapped_column(String(255), index=True)
    material: Mapped[str | None] = mapped_column(String(255), index=True)
    color: Mapped[str | None] = mapped_column(String(255), index=True)
    certificate: Mapped[str | None] = mapped_column(Text)
    tags: Mapped[str | None] = mapped_column(Text)
    search_text: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime,
        default=datetime.utcnow,
        onupdate=datetime.utcnow,
    )

    @property
    def is_new(self) -> bool:
        """Определяет статус новинки динамически, без хранения отдельного флага."""
        return self.created_at >= datetime.utcnow() - timedelta(days=7)

    prices: Mapped[list["Price"]] = relationship(cascade="all, delete-orphan", back_populates="product")
    stocks: Mapped[list["Stock"]] = relationship(cascade="all, delete-orphan", back_populates="product")
    properties: Mapped[list["ProductProperty"]] = relationship(cascade="all, delete-orphan", back_populates="product")
    analogs: Mapped[list["Analog"]] = relationship(cascade="all, delete-orphan", back_populates="product")
    barcodes: Mapped[list["Barcode"]] = relationship(cascade="all, delete-orphan", back_populates="product")
    images: Mapped[list["ProductImage"]] = relationship(cascade="all, delete-orphan", back_populates="product", order_by="ProductImage.image_order")


Index(
    "ix_products_normalized_code",
    func.lower(func.trim(Product.code)),
).ddl_if(dialect="postgresql")
Index(
    "ix_products_normalized_article",
    func.lower(func.trim(Product.article)),
).ddl_if(dialect="postgresql")


class Price(Base):
    __tablename__ = "prices"
    id: Mapped[int] = mapped_column(primary_key=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id", ondelete="CASCADE"), index=True)
    price_type: Mapped[str] = mapped_column(String(255), index=True)
    price_value: Mapped[float] = mapped_column(Float, nullable=False, default=0)
    product: Mapped[Product] = relationship(back_populates="prices")

    @property
    def value(self) -> float:
        return self.price_value


class Stock(Base):
    __tablename__ = "stocks"
    id: Mapped[int] = mapped_column(primary_key=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id", ondelete="CASCADE"), index=True)
    warehouse: Mapped[str] = mapped_column(String(255), index=True)
    quantity: Mapped[float] = mapped_column(Float, default=0)
    product: Mapped[Product] = relationship(back_populates="stocks")


class ProductProperty(Base):
    __tablename__ = "product_properties"
    id: Mapped[int] = mapped_column(primary_key=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id", ondelete="CASCADE"), index=True)
    property_code: Mapped[str | None] = mapped_column(String(255), index=True)
    name: Mapped[str] = mapped_column(String(255), index=True)
    value: Mapped[str | None] = mapped_column(Text)
    product: Mapped[Product] = relationship(back_populates="properties")


Index(
    "ix_product_properties_normalized_name_value",
    func.md5(func.lower(func.trim(ProductProperty.name))),
    func.md5(func.lower(func.trim(ProductProperty.value))),
).ddl_if(dialect="postgresql")


class Analog(Base):
    __tablename__ = "analogs"
    id: Mapped[int] = mapped_column(primary_key=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id", ondelete="CASCADE"), index=True)
    code: Mapped[str | None] = mapped_column(String(255), index=True)
    name: Mapped[str | None] = mapped_column(String(512))
    product: Mapped[Product] = relationship(back_populates="analogs")


class Barcode(Base):
    __tablename__ = "barcodes"
    id: Mapped[int] = mapped_column(primary_key=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id", ondelete="CASCADE"), index=True)
    value: Mapped[str] = mapped_column(String(255), index=True)
    product: Mapped[Product] = relationship(back_populates="barcodes")


class ProductImage(Base):
    __tablename__ = "product_images"
    __table_args__ = (UniqueConstraint("product_id", "image_order", name="uq_product_images_product_order"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id", ondelete="CASCADE"), index=True)
    image_order: Mapped[int] = mapped_column(Integer)
    image_url: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    product: Mapped[Product] = relationship(back_populates="images")

    @property
    def order(self) -> int:
        return self.image_order

    @property
    def url(self) -> str:
        return self.image_url


class Favorite(Base):
    __tablename__ = "favorites"
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id", ondelete="CASCADE"), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class ViewHistory(Base):
    __tablename__ = "view_history"
    id: Mapped[int] = mapped_column(primary_key=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id", ondelete="CASCADE"), index=True)
    viewed_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class ServiceLog(Base):
    __tablename__ = "service_logs"
    id: Mapped[int] = mapped_column(primary_key=True)
    level: Mapped[str] = mapped_column(String(32), default="info", index=True)
    event: Mapped[str] = mapped_column(String(255), index=True)
    message: Mapped[str] = mapped_column(Text)
    error_type: Mapped[str | None] = mapped_column(String(255), index=True)
    traceback: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)


class Notification(Base):
    __tablename__ = "notifications"
    id: Mapped[int] = mapped_column(primary_key=True)
    type: Mapped[str] = mapped_column(String(64), index=True)
    title: Mapped[str] = mapped_column(String(255))
    message: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)
    is_read: Mapped[bool] = mapped_column(Boolean, default=False, index=True)


class XmlServerSetting(Base):
    __tablename__ = "xml_server_settings"

    id: Mapped[int] = mapped_column(primary_key=True)
    protocol: Mapped[str] = mapped_column(String(16), default="FTP")
    host: Mapped[str] = mapped_column(String(255), default="")
    port: Mapped[int] = mapped_column(Integer, default=21)
    username: Mapped[str] = mapped_column(String(255), default="")
    password: Mapped[str] = mapped_column(String(255), default="")
    encrypted_password: Mapped[str] = mapped_column(Text, default="")
    xml_dir: Mapped[str] = mapped_column(String(512), default="/xml")
    connection_attempts: Mapped[int] = mapped_column(Integer, default=5)
    retry_delay_seconds: Mapped[int] = mapped_column(Integer, default=3)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class FtpConnectionLog(Base):
    __tablename__ = "ftp_connection_logs"

    id: Mapped[int] = mapped_column(primary_key=True)
    attempted_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)
    host: Mapped[str] = mapped_column(String(255))
    port: Mapped[int] = mapped_column(Integer)
    duration_ms: Mapped[float] = mapped_column(Float)
    attempt_number: Mapped[int] = mapped_column(Integer)
    success: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    error_type: Mapped[str | None] = mapped_column(String(255))
    error_message: Mapped[str | None] = mapped_column(Text)


class AutoImportState(Base):
    __tablename__ = "auto_import_state"

    id: Mapped[int] = mapped_column(primary_key=True)
    status: Mapped[str] = mapped_column(String(32), default="stopped")
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime)
    processed_files: Mapped[int] = mapped_column(Integer, default=0)
    successful_files: Mapped[int] = mapped_column(Integer, default=0)
    failed_files: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str | None] = mapped_column(Text)
    is_running: Mapped[bool] = mapped_column(Boolean, default=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class WarehouseSetting(Base):
    __tablename__ = "warehouse_settings"
    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(255), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class ProductTypeSetting(Base):
    __tablename__ = "product_type_settings"
    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(255), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class HistorySetting(Base):
    __tablename__ = "history_settings"

    id: Mapped[int] = mapped_column(primary_key=True)
    snapshot_type: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    save_for_next_month: Mapped[bool] = mapped_column(Boolean, default=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class AdminSession(Base):
    __tablename__ = "admin_sessions"

    id: Mapped[int] = mapped_column(primary_key=True)
    session_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    csrf_hash: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime, index=True)


class HistorySnapshot(Base):
    __tablename__ = "history_snapshots"
    __table_args__ = (
        UniqueConstraint("snapshot_type", "period", name="uq_history_snapshots_type_period"),
        Index("ix_history_snapshots_type_period", "snapshot_type", "period"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    snapshot_type: Mapped[str] = mapped_column(String(64), index=True)
    period: Mapped[date] = mapped_column(Date, index=True)
    source_property: Mapped[str] = mapped_column(String(255))
    source_value: Mapped[str] = mapped_column(String(255))
    creation_source: Mapped[str] = mapped_column(String(64))
    item_count: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(32), default="success")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    items: Mapped[list["HistorySnapshotItem"]] = relationship(
        cascade="all, delete-orphan",
        back_populates="snapshot",
        order_by="HistorySnapshotItem.id",
    )


class HistorySnapshotItem(Base):
    __tablename__ = "history_snapshot_items"
    __table_args__ = (UniqueConstraint("snapshot_id", "code", name="uq_history_snapshot_items_snapshot_code"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    snapshot_id: Mapped[int] = mapped_column(ForeignKey("history_snapshots.id", ondelete="CASCADE"), index=True)
    product_id: Mapped[int | None] = mapped_column(ForeignKey("products.id", ondelete="SET NULL"), nullable=True, index=True)
    code: Mapped[str] = mapped_column(String(128), index=True)
    article: Mapped[str | None] = mapped_column(String(255))
    name: Mapped[str] = mapped_column(String(512))
    base_price: Mapped[Decimal | None] = mapped_column(Numeric(18, 2), nullable=True)
    promo_price: Mapped[Decimal | None] = mapped_column(Numeric(18, 2), nullable=True)
    product_type_code: Mapped[str | None] = mapped_column(String(255))
    product_type_name: Mapped[str] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    snapshot: Mapped[HistorySnapshot] = relationship(back_populates="items")
    prices: Mapped[list["HistorySnapshotItemPrice"]] = relationship(
        cascade="all, delete-orphan",
        back_populates="item",
        order_by="HistorySnapshotItemPrice.id",
    )


class HistorySnapshotItemPrice(Base):
    __tablename__ = "history_snapshot_item_prices"

    id: Mapped[int] = mapped_column(primary_key=True)
    snapshot_item_id: Mapped[int] = mapped_column(
        ForeignKey("history_snapshot_items.id", ondelete="CASCADE"), index=True,
    )
    price_type: Mapped[str] = mapped_column(String(255), index=True)
    price_value: Mapped[Decimal] = mapped_column(Numeric(18, 2))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    item: Mapped[HistorySnapshotItem] = relationship(back_populates="prices")


class AnalogSelectionSetting(Base):
    __tablename__ = "analog_selection_settings"

    id: Mapped[int] = mapped_column(primary_key=True)
    primary_properties_json: Mapped[str] = mapped_column(Text, default="[]")
    minimum_similarity: Mapped[int] = mapped_column(Integer, default=60)
    maximum_analogs: Mapped[int] = mapped_column(Integer, default=10)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class ProductTypeChange(Base):
    __tablename__ = "product_type_changes"

    id: Mapped[int] = mapped_column(primary_key=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id", ondelete="CASCADE"), index=True)
    product_code: Mapped[str | None] = mapped_column(String(255))
    article: Mapped[str | None] = mapped_column(String(255))
    product_name: Mapped[str] = mapped_column(String(512))
    old_value: Mapped[str | None] = mapped_column(String(255))
    new_value: Mapped[str | None] = mapped_column(String(255))
    source: Mapped[str] = mapped_column(String(64), default="api")
    processed: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    changed_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)
    processed_at: Mapped[datetime | None] = mapped_column(DateTime)
    event_key: Mapped[str | None] = mapped_column(String(512), unique=True, index=True)
    claim_token: Mapped[str | None] = mapped_column(String(64), index=True)


class ProductPromotionState(Base):
    __tablename__ = "product_promotion_states"

    id: Mapped[int] = mapped_column(primary_key=True)
    article_key: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id", ondelete="CASCADE"), index=True)
    promo: Mapped[bool] = mapped_column(Boolean, default=False)
    current_value: Mapped[str | None] = mapped_column(String(255))
    version: Mapped[int] = mapped_column(Integer, default=0)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class MailSetting(Base):
    __tablename__ = "mail_settings"

    id: Mapped[int] = mapped_column(primary_key=True)
    smtp_host: Mapped[str] = mapped_column(String(255), default="")
    smtp_port: Mapped[int] = mapped_column(Integer, default=587)
    encryption: Mapped[str] = mapped_column(String(16), default="starttls")
    username: Mapped[str] = mapped_column(String(255), default="")
    encrypted_password: Mapped[str] = mapped_column(Text, default="")
    sender_name: Mapped[str] = mapped_column(String(255), default="VR Catalog")
    sender_email: Mapped[str] = mapped_column(String(255), default="")
    connection_status: Mapped[str] = mapped_column(String(32), default="not_configured")
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_sent_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_error: Mapped[str | None] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class NotificationScenarioSetting(Base):
    __tablename__ = "notification_scenario_settings"

    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    send_time: Mapped[str] = mapped_column(String(5), default="22:00")
    recipients_json: Mapped[str] = mapped_column(Text, default="[]")
    last_run_date: Mapped[str | None] = mapped_column(String(10), index=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class NotificationEmailHistory(Base):
    __tablename__ = "notification_email_history"

    id: Mapped[int] = mapped_column(primary_key=True)
    scenario_code: Mapped[str] = mapped_column(String(64), index=True)
    sent_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)
    recipients_json: Mapped[str] = mapped_column(Text)
    subject: Mapped[str] = mapped_column(String(512))
    body_html: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(32), index=True)
    error_message: Mapped[str | None] = mapped_column(Text)
    duration_ms: Mapped[float] = mapped_column(Float, default=0)


class CatalogCategory(Base):
    __tablename__ = "catalog_categories"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(255))
    source_path: Mapped[str] = mapped_column(String(512), unique=True)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    sort_order: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class CatalogSectionMapping(Base):
    __tablename__ = "catalog_section_mappings"
    id: Mapped[int] = mapped_column(primary_key=True)
    category_id: Mapped[int] = mapped_column(ForeignKey("catalog_categories.id"), index=True)
    name: Mapped[str] = mapped_column(String(255))
    normalized_name: Mapped[str] = mapped_column(String(255), index=True)
    source_path: Mapped[str] = mapped_column(String(512), unique=True)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    sort_order: Mapped[int] = mapped_column(Integer, default=0)


class CatalogSyncState(Base):
    __tablename__ = "catalog_sync_state"
    id: Mapped[int] = mapped_column(primary_key=True)
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime)
    status: Mapped[str] = mapped_column(String(32), default="pending")
    category_count: Mapped[int] = mapped_column(Integer, default=0)
    section_count: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str | None] = mapped_column(Text)


class UnneededFolderSnapshot(Base):
    """Folder products with zero target stock at baseline or already reported."""
    __tablename__ = "unneeded_folder_snapshot"

    product_code: Mapped[str] = mapped_column(String(128), primary_key=True)


class DeviceCertificate(Base):
    __tablename__ = "device_certificates"
    __table_args__ = (
        CheckConstraint("replaces_id <> id", name="ck_device_replacement_not_self"),
        CheckConstraint(
            "replaces_id IS NOT NULL OR (activated_at IS NULL AND NOT crl_pending)",
            name="ck_device_replacement_state",
        ),
        CheckConstraint("NOT crl_pending OR activated_at IS NOT NULL", name="ck_device_replacement_crl"),
        Index(
            "uq_device_pending_replacement", "replaces_id", unique=True,
            postgresql_where=text("replaces_id IS NOT NULL AND activated_at IS NULL AND revoked_at IS NULL"),
            sqlite_where=text("replaces_id IS NOT NULL AND activated_at IS NULL AND revoked_at IS NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(160))
    owner: Mapped[str] = mapped_column(String(160))
    comment: Mapped[str] = mapped_column(String(500))
    fingerprint: Mapped[str] = mapped_column(String(64), unique=True)
    public_key_fingerprint: Mapped[str] = mapped_column(String(64), unique=True)
    common_name: Mapped[str] = mapped_column(String(255))
    serial_number: Mapped[str | None] = mapped_column(String(40), unique=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime)
    replaces_id: Mapped[int | None] = mapped_column(ForeignKey("device_certificates.id", name="fk_device_replacement_original"))
    activated_at: Mapped[datetime | None] = mapped_column(DateTime)
    crl_pending: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))


class CatalogDictionary(Base):
    __tablename__ = "catalog_dictionary"

    id: Mapped[int] = mapped_column(primary_key=True)
    revision: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    dirty_since: Mapped[datetime | None] = mapped_column(DateTime)
    built_at: Mapped[datetime | None] = mapped_column(DateTime)
    filters: Mapped[list | None] = mapped_column(JSON(none_as_null=True))
    folders: Mapped[list | None] = mapped_column(JSON(none_as_null=True))
