"""Create Pancake-Pro Inbox & Media Library tables (v2.1)."""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0007_inbox_pro_tables"
down_revision = "0006_connector_tables"
branch_labels = None
depends_on = None


def _existing_tables() -> set[str]:
    if op.get_context().as_sql:
        return set()
    bind = op.get_bind()
    schema = op.get_context().version_table_schema
    return set(sa.inspect(bind).get_table_names(schema=schema))


def _ensure_index(table_name: str, index_name: str, columns: list[str], *, unique: bool = False) -> None:
    if op.get_context().as_sql:
        op.create_index(index_name, table_name, columns, unique=unique)
        return
    bind = op.get_bind()
    schema = op.get_context().version_table_schema
    existing_ix = {
        ix.get("name")
        for ix in sa.inspect(bind).get_indexes(table_name, schema=schema)
    }
    if index_name not in existing_ix:
        op.create_index(index_name, table_name, columns, unique=unique)


def upgrade() -> None:
    existing = _existing_tables()

    if "media_folders" not in existing:
        op.create_table(
            "media_folders",
            sa.Column("id", sa.String(length=64), primary_key=True, nullable=False),
            sa.Column("name", sa.String(length=128), nullable=False),
            sa.Column("slug", sa.String(length=128), nullable=False),
            sa.Column("color", sa.String(length=24), nullable=False, server_default="#f59e0b"),
            sa.Column("sort_order", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        )
    _ensure_index("media_folders", "ix_media_folders_slug", ["slug"], unique=True)

    if "media_assets" not in existing:
        op.create_table(
            "media_assets",
            sa.Column("id", sa.String(length=64), primary_key=True, nullable=False),
            sa.Column(
                "folder_id",
                sa.String(length=64),
                sa.ForeignKey("media_folders.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("sku", sa.String(length=64), nullable=True),
            sa.Column("title", sa.String(length=200), nullable=False, server_default=""),
            sa.Column("file_name", sa.String(length=256), nullable=False),
            sa.Column("mime_type", sa.String(length=64), nullable=False, server_default="image/png"),
            sa.Column("width", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("height", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("size_bytes", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("sha256_hex", sa.String(length=64), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        )
    _ensure_index("media_assets", "ix_media_assets_folder_id", ["folder_id"])
    _ensure_index("media_assets", "ix_media_assets_sku", ["sku"])
    _ensure_index("media_assets", "ix_media_assets_sha256_hex", ["sha256_hex"])

    if "quick_reply_shortcuts" not in existing:
        op.create_table(
            "quick_reply_shortcuts",
            sa.Column("id", sa.String(length=64), primary_key=True, nullable=False),
            sa.Column("shortcut", sa.String(length=64), nullable=False),
            sa.Column("title", sa.String(length=160), nullable=False),
            sa.Column("category", sa.String(length=32), nullable=False, server_default="CHINH_SACH"),
            sa.Column("body_text", sa.Text(), nullable=False),
            sa.Column("media_asset_ids_json", sa.Text(), nullable=False, server_default="[]"),
            sa.Column("usage_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        )
    _ensure_index("quick_reply_shortcuts", "ix_quick_reply_shortcuts_shortcut", ["shortcut"], unique=True)

    if "conversation_tag_assignments" not in existing:
        op.create_table(
            "conversation_tag_assignments",
            sa.Column("id", sa.String(length=64), primary_key=True, nullable=False),
            sa.Column(
                "conversation_id",
                sa.String(length=64),
                sa.ForeignKey("conversations.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("tag_key", sa.String(length=48), nullable=False),
            sa.Column("tag_label", sa.String(length=80), nullable=False),
            sa.Column("tag_color", sa.String(length=24), nullable=False, server_default="#f59e0b"),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.UniqueConstraint("conversation_id", "tag_key", name="uq_conv_tag_key"),
        )
    _ensure_index("conversation_tag_assignments", "ix_conversation_tag_assignments_conversation_id", ["conversation_id"])
    _ensure_index("conversation_tag_assignments", "ix_conversation_tag_assignments_tag_key", ["tag_key"])

    if "conversation_internal_notes" not in existing:
        op.create_table(
            "conversation_internal_notes",
            sa.Column("id", sa.String(length=64), primary_key=True, nullable=False),
            sa.Column(
                "conversation_id",
                sa.String(length=64),
                sa.ForeignKey("conversations.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("author", sa.String(length=64), nullable=False, server_default="Sale"),
            sa.Column("note_text", sa.Text(), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        )
    _ensure_index("conversation_internal_notes", "ix_conversation_internal_notes_conversation_id", ["conversation_id"])


def downgrade() -> None:
    existing = _existing_tables()
    is_sql = bool(op.get_context().as_sql)
    for tbl in (
        "conversation_internal_notes",
        "conversation_tag_assignments",
        "quick_reply_shortcuts",
        "media_assets",
        "media_folders",
    ):
        if is_sql or tbl in existing:
            op.drop_table(tbl)
