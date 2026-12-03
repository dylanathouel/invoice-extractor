"""unique active document per content

Revision ID: ed6fe70228e7
Revises: e5b47c90d71b
Create Date: 2026-12-03 12:10:18.206731

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "ed6fe70228e7"
down_revision: str | Sequence[str] | None = "e5b47c90d71b"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema.

    The non-unique index becomes a partial UNIQUE index (ADR 0011). This
    fails if a tenant already has two non-failed documents with the same
    content: mark the extra ones failed before upgrading.
    """
    op.drop_index(op.f("ix_documents_tenant_id_sha256"), table_name="documents")
    op.create_index(
        "uq_documents_tenant_id_sha256_active",
        "documents",
        ["tenant_id", "sha256"],
        unique=True,
        postgresql_where=sa.text("status <> 'failed'"),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index(
        "uq_documents_tenant_id_sha256_active",
        table_name="documents",
        postgresql_where=sa.text("status <> 'failed'"),
    )
    op.create_index(
        op.f("ix_documents_tenant_id_sha256"),
        "documents",
        ["tenant_id", "sha256"],
        unique=False,
    )
