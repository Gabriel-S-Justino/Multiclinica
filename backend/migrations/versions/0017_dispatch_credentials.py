"""Identify the credentials and time used for a WhatsApp delivery attempt."""

from alembic import op

revision = "0017"
down_revision = "0016"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE message_dispatches ADD COLUMN config_version integer")
    op.execute("ALTER TABLE message_dispatches ADD COLUMN attempted_at timestamptz")
    # Runtime can insert/read contacts, but cannot edit them. Expose only a
    # tenant-scoped row lock instead of granting UPDATE merely for FOR SHARE.
    op.execute("""
        CREATE FUNCTION public.lock_messaging_contact(p_contact uuid) RETURNS boolean
        LANGUAGE sql VOLATILE SECURITY DEFINER
        SET search_path = pg_catalog, public AS $$
          SELECT active FROM public.contacts
          WHERE id = p_contact
            AND tenant_id::text = current_setting('app.tenant_id', true)
          FOR SHARE;
        $$
    """)
    op.execute("REVOKE ALL ON FUNCTION public.lock_messaging_contact(uuid) FROM PUBLIC")
    op.execute("GRANT EXECUTE ON FUNCTION public.lock_messaging_contact(uuid) TO clinic_runtime")


def downgrade() -> None:
    op.execute("DROP FUNCTION public.lock_messaging_contact(uuid)")
    op.execute(
        "ALTER TABLE message_dispatches DROP COLUMN attempted_at, DROP COLUMN config_version"
    )
