"""Index resource and step assignment lookups.

Revision ID: f2a9c7d4b180
Revises: e7c4a2b9f630
"""

from alembic import op

revision = "f2a9c7d4b180"
down_revision = "e7c4a2b9f630"
branch_labels = None
depends_on = None


def upgrade():
    op.create_index(
        "ix_resource_assignment_resource_id", "resource_assignment", ["resource_id"]
    )
    op.create_index(
        "ix_resource_assignment_step_id", "resource_assignment", ["step_id"]
    )


def downgrade():
    op.drop_index("ix_resource_assignment_step_id", table_name="resource_assignment")
    op.drop_index(
        "ix_resource_assignment_resource_id", table_name="resource_assignment"
    )
