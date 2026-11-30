"""enable pgmq

Revision ID: a1b2c3d4e5f6
Revises: 5394e6be6789
Create Date: 2026-11-26 12:00:00.000000

"""

from collections.abc import Sequence
from pathlib import Path

import sqlalchemy as sa
from alembic import op
from sqlalchemy.util.concurrency import await_only

# revision identifiers, used by Alembic.
revision: str = "a1b2c3d4e5f6"
down_revision: str | Sequence[str] | None = "5394e6be6789"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Enable pgmq (extension or SQL-only fallback on Neon) and create queues."""
    bind = op.get_bind()
    has_extension = bind.execute(
        sa.text("SELECT 1 FROM pg_available_extensions WHERE name = 'pgmq'")
    ).scalar()

    if has_extension:
        op.execute("CREATE EXTENSION IF NOT EXISTS pgmq;")
    else:
        schema_exists = bind.execute(
            sa.text(
                "SELECT 1 FROM information_schema.schemata WHERE schema_name = 'pgmq'"
            )
        ).scalar()
        if not schema_exists:
            saved_path = bind.execute(
                sa.text("SELECT current_setting('search_path')")
            ).scalar_one()
            sql_path = Path(__file__).resolve().parent.parent / "sql" / "pgmq.sql"
            pgmq_sql = sql_path.read_text(encoding="utf-8")
            raw_conn = bind.connection.driver_connection
            await_only(raw_conn.execute(pgmq_sql))
            # pgmq.sql sets local search_path = 'pg_catalog, pg_temp'; restore it
            bind.execute(
                sa.text("SELECT set_config('search_path', :p, true)"),
                {"p": saved_path},
            )

    op.execute(
        """
        DO $$
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM pgmq.meta WHERE queue_name = 'clicks') THEN
                PERFORM pgmq.create('clicks');
            END IF;
            IF NOT EXISTS (SELECT 1 FROM pgmq.meta WHERE queue_name = 'emails') THEN
                PERFORM pgmq.create('emails');
            END IF;
        END $$;
        """
    )

    # Remove old Phase 9a DIY queue tables once pgmq queues are active
    op.execute("DROP TABLE IF EXISTS jobs_dead CASCADE;")
    op.execute("DROP TABLE IF EXISTS jobs CASCADE;")


def downgrade() -> None:
    """Drop pgmq queues/schema and restore Phase 9a tables."""
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM information_schema.schemata WHERE schema_name = 'pgmq'
            ) THEN
                IF EXISTS (SELECT 1 FROM pgmq.meta WHERE queue_name = 'clicks') THEN
                    PERFORM pgmq.drop_queue('clicks');
                END IF;
                IF EXISTS (SELECT 1 FROM pgmq.meta WHERE queue_name = 'emails') THEN
                    PERFORM pgmq.drop_queue('emails');
                END IF;
            END IF;
        END $$;
        """
    )
    op.execute("DROP EXTENSION IF EXISTS pgmq CASCADE;")
    op.execute("DROP SCHEMA IF EXISTS pgmq CASCADE;")

    op.create_table(
        "jobs",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("queue", sa.String(length=64), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("max_attempts", sa.Integer(), server_default="5", nullable=False),
        sa.Column(
            "run_after",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("locked_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_jobs_queue_run_after",
        "jobs",
        ["queue", "run_after", "locked_until"],
        unique=False,
    )
    op.create_table(
        "jobs_dead",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("original_job_id", sa.Integer(), nullable=False),
        sa.Column("queue", sa.String(length=64), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "failed_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
    )
