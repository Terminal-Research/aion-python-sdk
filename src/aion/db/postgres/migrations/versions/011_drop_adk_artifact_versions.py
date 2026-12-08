"""Drop the SDK schema's table of ADK artifact version numbers.

Revision ``010`` created ``adk_artifact_versions`` in the SDK's own schema.
The ADK plugin keeps the numbers in its own schema instead, in
``aion_adk.adk_artifact_versions``, and its migrations copied the rows of this
table there once (``aion.adk.server.tables``). The SDK of 0.2.1 already left
this table unused, so its servers keep working on a database this revision
migrated. A server of 0.2.0 deletes from it whenever it deletes a context,
whatever the framework, so there its context deletions fail.

The SDK's migrations run before the frameworks', so on a database that skips
0.2.1 the table is gone before the ADK migrations look for it, and only the
numbers whose artifacts never reached a task are lost: the artifact service
numbers from the task tables as well.

The table and column names are written out here rather than imported: this
revision has to describe the schema as it was when it ran.

Revision ID: 011
Revises: 010
"""

from alembic import op
import sqlalchemy as sa


revision = "011"
down_revision = "010"
branch_labels = None
depends_on = None

_TABLE = "adk_artifact_versions"


def upgrade() -> None:
    """Drop the table and the numbers it holds."""
    op.drop_table(_TABLE)


def downgrade() -> None:
    """Create the table again as ``010`` left it, empty: the numbers stay in the ADK schema."""
    op.create_table(
        _TABLE,
        sa.Column("agent_id", sa.Text(), nullable=False),
        sa.Column("owner_scope", sa.Text(), nullable=False),
        sa.Column("context_id", sa.Text(), nullable=False),
        sa.Column("artifact_name", sa.Text(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("clock_timestamp()"),
        ),
        sa.PrimaryKeyConstraint("agent_id", "owner_scope", "context_id", "artifact_name", "version"),
    )
