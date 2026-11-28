"""Track consent, queue progress and provider health."""

from alembic import op

revision = "0016"
down_revision = "0015"
branch_labels = None
depends_on = None

DELIVERY = "public.set_clinic_whatsapp_delivery(uuid,boolean,text)"
LEGACY = "public.set_clinic_whatsapp_delivery(uuid,boolean)"


def upgrade() -> None:
    op.execute("ALTER TABLE messaging_sessions ADD COLUMN consent_at timestamptz")
    op.execute("ALTER TABLE inbound_jobs ADD COLUMN sender_key varchar(64)")
    op.execute("ALTER TABLE inbound_jobs ADD COLUMN received_at timestamptz")
    op.execute("ALTER TABLE inbound_jobs ADD COLUMN processed_at timestamptz")
    op.execute(
        "ALTER TABLE message_dispatches ADD COLUMN consent_ack boolean NOT NULL DEFAULT false"
    )
    op.execute("ALTER TABLE ai_usage ADD COLUMN config_version integer")
    op.execute("ALTER TABLE ai_usage ADD COLUMN provider_error varchar(40)")
    op.execute("GRANT UPDATE(provider_error) ON ai_usage TO clinic_runtime")
    op.execute(
        "CREATE INDEX inbound_pending_sender ON inbound_jobs "
        "(channel_id, sender_key, sequence) WHERE status = 'pending'"
    )
    op.execute(
        "CREATE INDEX ai_usage_config_recent ON ai_usage (tenant_id, config_version, created_at DESC)"
    )
    op.execute("""
        CREATE FUNCTION public.set_clinic_whatsapp_delivery(
            p_channel uuid, p_enabled boolean, p_graph_version text
        ) RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER
        SET search_path = pg_catalog, public AS $fn$
        BEGIN
          IF p_enabled AND (p_graph_version IS NULL OR p_graph_version !~ '^v[0-9]{1,3}\\.0$')
          THEN RETURN false; END IF;
          IF NOT public.set_clinic_whatsapp_delivery(p_channel, p_enabled)
          THEN RETURN false; END IF;
          IF p_enabled THEN
            UPDATE public.messaging_channels SET graph_version = p_graph_version
              WHERE id = p_channel;
          END IF;
          RETURN true;
        END
        $fn$
    """)
    op.execute(f"REVOKE ALL ON FUNCTION {DELIVERY} FROM PUBLIC")
    op.execute(f"GRANT EXECUTE ON FUNCTION {DELIVERY} TO clinic_runtime")
    op.execute(f"REVOKE EXECUTE ON FUNCTION {LEGACY} FROM clinic_runtime")


def downgrade() -> None:
    op.execute(f"GRANT EXECUTE ON FUNCTION {LEGACY} TO clinic_runtime")
    op.execute(f"DROP FUNCTION {DELIVERY}")
    op.execute("DROP INDEX ai_usage_config_recent")
    op.execute("DROP INDEX inbound_pending_sender")
    op.execute("ALTER TABLE ai_usage DROP COLUMN provider_error, DROP COLUMN config_version")
    op.execute("ALTER TABLE message_dispatches DROP COLUMN consent_ack")
    op.execute(
        "ALTER TABLE inbound_jobs DROP COLUMN processed_at, DROP COLUMN received_at, DROP COLUMN sender_key"
    )
    op.execute("ALTER TABLE messaging_sessions DROP COLUMN consent_at")
