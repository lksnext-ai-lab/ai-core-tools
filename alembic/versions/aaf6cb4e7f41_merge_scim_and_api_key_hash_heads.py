"""merge scim and api key hash heads

Revision ID: aaf6cb4e7f41
Revises: 9c7cea039bb7, apikeyhash002
Create Date: 2026-12-31 11:02:55.257635

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = 'aaf6cb4e7f41'
down_revision = ('9c7cea039bb7', 'apikeyhash002')
branch_labels = None
depends_on = None


def upgrade():
    pass


def downgrade():
    pass
