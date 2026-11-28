"""Store provider usage independently of the interpretation reservation."""

from alembic import op

revision = "0015"
down_revision = "0014"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE ai_usage DROP CONSTRAINT ai_usage_check")
    op.execute("ALTER TABLE ai_usage ALTER COLUMN used_tokens TYPE bigint")
    op.execute(
        "ALTER TABLE ai_usage ADD CONSTRAINT ai_usage_token_bounds "
        "CHECK (reserved_tokens > 0 AND used_tokens >= 0)"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE ai_usage DROP CONSTRAINT ai_usage_token_bounds")
    op.execute(
        "ALTER TABLE ai_usage ALTER COLUMN used_tokens TYPE integer "
        "USING least(used_tokens, reserved_tokens)"
    )
    op.execute(
        "ALTER TABLE ai_usage ADD CONSTRAINT ai_usage_check "
        "CHECK (reserved_tokens > 0 AND used_tokens >= 0 AND used_tokens <= reserved_tokens)"
    )
