"""APIKey: store a SHA-256 digest and a short prefix instead of the raw key.

Existing keys keep working: the digest is computed from the stored value, with the
same algorithm as utils.security.hash_api_key. ``key_prefix`` (first 8 characters)
keeps the preview shown in the UI.

The column is converted in place with ALTER COLUMN ... TYPE ... USING on purpose:
that rewrites the table, so no raw key is left behind in old row versions. A dropped
column would stay readable on disk.

The digest cannot be reversed, so the downgrade cannot restore the keys. It fills
``key`` with an unusable random value and deactivates every key: after a rollback,
all API keys must be issued again.

Revision ID: apikeyhash002
Revises: admlog001
Create Date: 2026-12-23
"""

import secrets

import sqlalchemy as sa

from alembic import op

revision = "apikeyhash002"
down_revision = "admlog001"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("APIKey", sa.Column("key_prefix", sa.String(8), nullable=True))
    op.execute('UPDATE "APIKey" SET key_prefix = left(key, 8)')
    op.alter_column("APIKey", "key_prefix", nullable=False)
    op.execute(
        'ALTER TABLE "APIKey" ALTER COLUMN key TYPE VARCHAR(64) '
        "USING encode(sha256(convert_to(key, 'UTF8')), 'hex')"
    )
    op.alter_column("APIKey", "key", new_column_name="key_hash")


def downgrade():
    op.alter_column("APIKey", "key_hash", new_column_name="key")
    # Never leave the digests in ``key``: the previous code compares that column with
    # the value the caller sends, so each digest would become a valid credential.
    api_key = sa.table(
        "APIKey",
        sa.column("key_id", sa.Integer),
        sa.column("key", sa.String),
        sa.column("key_prefix", sa.String),
        sa.column("is_active", sa.Boolean),
    )
    bind = op.get_bind()
    for key_id, prefix in bind.execute(sa.select(api_key.c.key_id, api_key.c.key_prefix)).all():
        bind.execute(
            api_key.update()
            .where(api_key.c.key_id == key_id)
            .values(key=prefix + secrets.token_hex(24), is_active=False)
        )
    op.drop_column("APIKey", "key_prefix")
