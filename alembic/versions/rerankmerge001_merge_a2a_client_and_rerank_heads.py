"""merge a2a client and rerank services heads

Both branches revise `siloidx001`: `a2ac001` (A2A client connections) and the rag-config / rerank chain
ending in `rerank002`. They touch different tables, so the merge changes no schema.

Revision ID: rerankmerge001
Revises: a2ac001, rerank002
Create Date: 2026-12-09

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = 'rerankmerge001'
down_revision = ('a2ac001', 'rerank002')
branch_labels = None
depends_on = None


def upgrade():
    pass


def downgrade():
    pass
