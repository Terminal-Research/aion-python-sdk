"""Follow running turns: the task journal by task and position, and the turn that answers in each context.

``task_events`` gains an index on ``(task_id, seq)``. Every subscriber of a
task follows its events through a2a-sdk's ``DatabaseTaskEventStream``: it
reads the events of one task after the position it has seen
(``WHERE task_id = ... AND seq > ... ORDER BY seq``), every poll interval,
for as long as it follows. A server follows the task of every turn it runs,
to stop the turn when another writer ends the task, so these reads run all
the time. The index on ``(task_id, seq)`` answers each one from the new rows
alone; the index on ``task_id`` alone makes every poll read all the events of
the task again. The index on ``task_id`` stays.

``context_reservations`` gains the turn that answers in the context now. The
framework state of a context - its LangGraph thread, its ADK session - is
written by one turn at a time:

* ``turn_task_id`` - the task whose turn holds the context; NULL when no turn
  does;
* ``turn_taken_at`` - when that turn took the context, on the database's
  clock, so the clocks of the servers do not matter.

Both are NULL for every existing context: no turn holds it. A nullable column
without a default is added to the catalog alone, without rewriting the
table. The previous release reads the journal the same way, neither reads nor
writes the turn columns, and works on this schema.

The table, column and index names are written out here rather than imported:
this revision has to describe the schema as it was when it ran.

Revision ID: 012
Revises: 011
"""

from alembic import op
import sqlalchemy as sa


revision = "012"
down_revision = "011"
branch_labels = None
depends_on = None

_EVENTS = "task_events"
_BY_TASK_AND_SEQ = "ix_task_events_task_id_seq"
_RESERVATIONS = "context_reservations"


def upgrade() -> None:
    """Index the journal by task and position, and add the turn holding each context."""
    op.create_index(_BY_TASK_AND_SEQ, _EVENTS, ["task_id", "seq"])
    op.add_column(_RESERVATIONS, sa.Column("turn_task_id", sa.Text(), nullable=True))
    op.add_column(_RESERVATIONS, sa.Column("turn_taken_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    """Drop the turn holding each context and the index by task and position."""
    op.drop_column(_RESERVATIONS, "turn_taken_at")
    op.drop_column(_RESERVATIONS, "turn_task_id")
    op.drop_index(_BY_TASK_AND_SEQ, table_name=_EVENTS)
