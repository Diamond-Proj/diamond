"""add home_directory to endpoints

Revision ID: c7a2d5e8f1b4
Revises: b4e1f0a2c9d3
Create Date: 2026-12-09 12:00:00.000000

"""

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision = "c7a2d5e8f1b4"
down_revision = "b4e1f0a2c9d3"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("endpoints", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column("home_directory", sa.String(length=255), nullable=True)
        )


def downgrade():
    with op.batch_alter_table("endpoints", schema=None) as batch_op:
        batch_op.drop_column("home_directory")
