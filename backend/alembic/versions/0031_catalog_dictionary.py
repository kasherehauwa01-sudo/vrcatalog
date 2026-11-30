"""Small persistent snapshots for catalog filter and folder dictionaries."""
import sqlalchemy as sa
from alembic import op

revision = "0031_catalog_dictionary"
down_revision = "0030_device_pkcs12_replacement"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "catalog_dictionary",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("revision", sa.Integer(), server_default="0", nullable=False),
        sa.Column("dirty_since", sa.DateTime()),
        sa.Column("built_at", sa.DateTime()),
        sa.Column("filters", sa.JSON()),
        sa.Column("folders", sa.JSON()),
    )


def downgrade():
    op.drop_table("catalog_dictionary")
