"""Declare slot multiplicity and allow distinct resources per run/slot/step."""

import sqlalchemy as sa
from alembic import op

revision = "d6b8a3c1f920"
down_revision = "a12f9d4b7e30"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "resource_slot",
        sa.Column("multiple", sa.Boolean(), server_default="0", nullable=False),
    )
    with op.batch_alter_table("resource_assignment") as batch:
        batch.drop_constraint("uq_run_slot_step", type_="unique")
        batch.create_unique_constraint(
            "uq_run_slot_step_resource",
            ["process_run_id", "resource_slot_id", "step_id", "resource_id"],
        )


def downgrade():
    duplicates = (
        op.get_bind()
        .execute(
            sa.text("""
            SELECT process_run_id, resource_slot_id, step_id
            FROM resource_assignment
            GROUP BY process_run_id, resource_slot_id, step_id
            HAVING COUNT(*) > 1
        """)
        )
        .first()
    )
    if duplicates:
        raise ValueError(
            "Cannot downgrade slots with multiple resource assignments in a "
            "run/slot/step group; remove duplicate assignments before retrying"
        )
    with op.batch_alter_table("resource_assignment") as batch:
        batch.drop_constraint("uq_run_slot_step_resource", type_="unique")
        batch.create_unique_constraint(
            "uq_run_slot_step", ["process_run_id", "resource_slot_id", "step_id"]
        )
    with op.batch_alter_table("resource_slot") as batch:
        batch.drop_column("multiple")
