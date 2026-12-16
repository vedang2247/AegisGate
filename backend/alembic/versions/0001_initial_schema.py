"""Initial schema with double-entry balanced journal and immutable audit triggers.

Revision ID: 0001_initial_schema
Revises:
Create Date: 2026-12-17 00:00:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0001_initial_schema"
down_revision: Union[str, None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "tenants",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("api_key_hash", sa.String(length=64), nullable=False),
        sa.Column("is_active", sa.Boolean(), server_default="true", nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
    )

    op.create_table(
        "tenant_policies",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("tenant_id", sa.String(length=64), nullable=False),
        sa.Column("auto_approve_limit_cents", sa.BigInteger(), nullable=False),
        sa.Column("max_refund_window_days", sa.Integer(), nullable=False),
        sa.Column("daily_auto_refund_cap_cents", sa.BigInteger(), nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("auto_approve_limit_cents >= 0", name="ck_policy_auto_limit_nonneg"),
        sa.CheckConstraint("max_refund_window_days > 0", name="ck_policy_window_pos"),
        sa.CheckConstraint("daily_auto_refund_cap_cents >= 0", name="ck_policy_daily_cap_nonneg"),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("tenant_id"),
    )

    op.create_table(
        "orders",
        sa.Column("tenant_id", sa.String(length=64), nullable=False),
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("customer_email", sa.String(length=255), nullable=False),
        sa.Column("total_cents", sa.BigInteger(), nullable=False),
        sa.Column("refunded_cents", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("purchased_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("total_cents > 0", name="ck_orders_total_pos"),
        sa.CheckConstraint(
            "refunded_cents >= 0 AND refunded_cents <= total_cents",
            name="ck_orders_refunded_bounds",
        ),
        sa.CheckConstraint(
            "status IN ('PAID', 'PARTIALLY_REFUNDED', 'REFUNDED', 'CHARGEBACK', 'CANCELLED')",
            name="ck_orders_status_valid",
        ),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("tenant_id", "id"),
    )

    op.create_table(
        "refund_requests",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("tenant_id", sa.String(length=64), nullable=False),
        sa.Column("order_id", sa.String(length=64), nullable=False),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.Column("requested_cents", sa.BigInteger(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("actor_role", sa.String(length=32), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("policy_verdict", sa.String(length=32), nullable=True),
        sa.Column(
            "guardrail_flags",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column("approval_task_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("journal_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("trace_id", sa.String(length=64), nullable=False),
        sa.Column("denial_reason", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("requested_cents > 0", name="ck_refund_requests_cents_pos"),
        sa.ForeignKeyConstraint(
            ["tenant_id", "order_id"],
            ["orders.tenant_id", "orders.id"],
            name="fk_refund_requests_order",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("tenant_id", "idempotency_key", name="uq_refund_requests_tenant_idempotency"),
    )
    op.create_index(
        "ix_refund_requests_tenant_created", "refund_requests", ["tenant_id", "created_at"]
    )

    op.create_table(
        "ledger_entries",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("journal_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("tenant_id", sa.String(length=64), nullable=False),
        sa.Column("order_id", sa.String(length=64), nullable=False),
        sa.Column("refund_request_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("entry_type", sa.String(length=16), nullable=False),
        sa.Column("account_name", sa.String(length=64), nullable=False),
        sa.Column("amount_cents", sa.BigInteger(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("entry_type IN ('DEBIT', 'CREDIT')", name="ck_ledger_entry_type"),
        sa.CheckConstraint(
            "account_name IN ('MERCHANT_REFUND_EXPENSE', 'CUSTOMER_REFUND_PAYABLE')",
            name="ck_ledger_account_name",
        ),
        sa.CheckConstraint("amount_cents > 0", name="ck_ledger_amount_pos"),
        sa.ForeignKeyConstraint(["refund_request_id"], ["refund_requests.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(
            ["tenant_id", "order_id"],
            ["orders.tenant_id", "orders.id"],
            name="fk_ledger_entries_order",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_ledger_entries_tenant_journal", "ledger_entries", ["tenant_id", "journal_id"])
    op.create_index("ix_ledger_entries_tenant_order", "ledger_entries", ["tenant_id", "order_id"])

    op.create_table(
        "approval_tasks",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("tenant_id", sa.String(length=64), nullable=False),
        sa.Column("refund_request_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("order_id", sa.String(length=64), nullable=False),
        sa.Column("requested_cents", sa.BigInteger(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("decided_by_role", sa.String(length=32), nullable=True),
        sa.Column("decision_note", sa.Text(), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("status IN ('PENDING', 'APPROVED', 'REJECTED')", name="ck_approval_tasks_status"),
        sa.ForeignKeyConstraint(["refund_request_id"], ["refund_requests.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("tenant_id", "refund_request_id", name="uq_approval_tasks_tenant_refund"),
    )
    op.create_index("ix_approval_tasks_tenant_status", "approval_tasks", ["tenant_id", "status"])

    op.create_table(
        "agent_audit_events",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("tenant_id", sa.String(length=64), nullable=False),
        sa.Column("refund_request_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("trace_id", sa.String(length=64), nullable=False),
        sa.Column("actor_role", sa.String(length=32), nullable=False),
        sa.Column("event_type", sa.String(length=64), nullable=False),
        sa.Column(
            "payload",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_agent_audit_events_tenant_created", "agent_audit_events", ["tenant_id", "created_at"])
    op.create_index("ix_agent_audit_events_tenant_trace", "agent_audit_events", ["tenant_id", "trace_id"])

    op.create_table(
        "trace_spans",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("tenant_id", sa.String(length=64), nullable=False),
        sa.Column("trace_id", sa.String(length=64), nullable=False),
        sa.Column("span_id", sa.String(length=32), nullable=False),
        sa.Column("parent_span_id", sa.String(length=32), nullable=True),
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column(
            "attributes",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("duration_ms", sa.Double(), nullable=False),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_trace_spans_tenant_trace_started",
        "trace_spans",
        ["tenant_id", "trace_id", "started_at"],
    )

    # Double-entry balanced journal constraint trigger (DEFERRABLE INITIALLY DEFERRED)
    op.execute(
        """
        CREATE OR REPLACE FUNCTION fn_verify_journal_balance(target_journal UUID)
        RETURNS VOID AS $$
        DECLARE
            debit_total BIGINT;
            credit_total BIGINT;
            debit_count INTEGER;
            credit_count INTEGER;
            row_count INTEGER;
        BEGIN
            SELECT
                COALESCE(SUM(CASE WHEN entry_type = 'DEBIT' THEN amount_cents ELSE 0 END), 0),
                COALESCE(SUM(CASE WHEN entry_type = 'CREDIT' THEN amount_cents ELSE 0 END), 0),
                COALESCE(SUM(CASE WHEN entry_type = 'DEBIT' AND account_name = 'MERCHANT_REFUND_EXPENSE' THEN 1 ELSE 0 END), 0),
                COALESCE(SUM(CASE WHEN entry_type = 'CREDIT' AND account_name = 'CUSTOMER_REFUND_PAYABLE' THEN 1 ELSE 0 END), 0),
                COUNT(*)
            INTO debit_total, credit_total, debit_count, credit_count, row_count
            FROM ledger_entries
            WHERE journal_id = target_journal;

            IF row_count = 0 THEN
                RETURN;
            END IF;

            IF row_count <> 2
               OR debit_count <> 1
               OR credit_count <> 1
               OR debit_total <= 0
               OR debit_total <> credit_total THEN
                RAISE EXCEPTION 'Unbalanced double-entry journal %: rows=%, debits=%, credits=%',
                    target_journal, row_count, debit_total, credit_total;
            END IF;
        END;
        $$ LANGUAGE plpgsql;
        """
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION fn_check_balanced_journal()
        RETURNS TRIGGER AS $$
        BEGIN
            IF TG_OP = 'UPDATE' AND OLD.journal_id IS DISTINCT FROM NEW.journal_id THEN
                PERFORM fn_verify_journal_balance(OLD.journal_id);
                PERFORM fn_verify_journal_balance(NEW.journal_id);
            ELSE
                PERFORM fn_verify_journal_balance(COALESCE(NEW.journal_id, OLD.journal_id));
            END IF;
            RETURN NULL;
        END;
        $$ LANGUAGE plpgsql;
        """
    )

    op.execute(
        """
        CREATE CONSTRAINT TRIGGER trg_balanced_journal
        AFTER INSERT OR UPDATE OR DELETE ON ledger_entries
        DEFERRABLE INITIALLY DEFERRED
        FOR EACH ROW
        EXECUTE FUNCTION fn_check_balanced_journal();
        """
    )

    # Append-only immutable audit log trigger
    op.execute(
        """
        CREATE OR REPLACE FUNCTION fn_audit_immutable()
        RETURNS TRIGGER AS $$
        BEGIN
            RAISE EXCEPTION 'agent_audit_events is immutable: % is not permitted', TG_OP;
        END;
        $$ LANGUAGE plpgsql;
        """
    )

    op.execute(
        """
        CREATE TRIGGER trg_audit_immutable
        BEFORE UPDATE OR DELETE ON agent_audit_events
        FOR EACH ROW
        EXECUTE FUNCTION fn_audit_immutable();
        """
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS trg_audit_immutable ON agent_audit_events;")
    op.execute("DROP FUNCTION IF EXISTS fn_audit_immutable();")
    op.execute("DROP TRIGGER IF EXISTS trg_balanced_journal ON ledger_entries;")
    op.execute("DROP FUNCTION IF EXISTS fn_check_balanced_journal();")
    op.execute("DROP FUNCTION IF EXISTS fn_verify_journal_balance(UUID);")

    op.drop_index("ix_trace_spans_tenant_trace_started", table_name="trace_spans")
    op.drop_table("trace_spans")
    op.drop_index("ix_agent_audit_events_tenant_trace", table_name="agent_audit_events")
    op.drop_index("ix_agent_audit_events_tenant_created", table_name="agent_audit_events")
    op.drop_table("agent_audit_events")
    op.drop_index("ix_approval_tasks_tenant_status", table_name="approval_tasks")
    op.drop_table("approval_tasks")
    op.drop_index("ix_ledger_entries_tenant_order", table_name="ledger_entries")
    op.drop_index("ix_ledger_entries_tenant_journal", table_name="ledger_entries")
    op.drop_table("ledger_entries")
    op.drop_index("ix_refund_requests_tenant_created", table_name="refund_requests")
    op.drop_table("refund_requests")
    op.drop_table("orders")
    op.drop_table("tenant_policies")
    op.drop_table("tenants")
