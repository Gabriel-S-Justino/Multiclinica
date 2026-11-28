"""Exercise quota decisions without a database server; SQL integration is tested separately."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

from sqlalchemy.sql.dml import Update

from backend.application import ai_quota


class QuotaDB:
    def __init__(self):
        self.rows = []
        self.now = datetime(2026, 11, 28, tzinfo=UTC)

    def execute(self, statement, *_args):
        if isinstance(statement, Update):
            for row in self.rows:
                if row.status == "reserved" and row.created_at < self.now - timedelta(minutes=5):
                    row.status = "abandoned"
                    row.used_tokens = 0

    def add(self, row):
        self.rows.append(row)

    def flush(self):
        pass

    def scalar(self, statement, *_args):
        sql = str(statement)
        params = statement.compile().params
        if "clock_timestamp" in sql:
            return self.now
        if "sum(" in sql:
            assert "status !=" in sql
            rows = [row for row in self.rows if row.status != "abandoned"]
            if any(key.startswith("conversation_key") for key in params):
                key = next(
                    value for key, value in params.items() if key.startswith("conversation_key")
                )
                rows = [row for row in rows if row.conversation_key == key]
            return sum(row.reserved_tokens for row in rows)
        if any(key.startswith("request_key") for key in params):
            key = next(value for key, value in params.items() if key.startswith("request_key"))
            return next((row for row in self.rows if row.request_key == key), None)
        if any(key.startswith("id_") for key in params):
            key = next(value for key, value in params.items() if key.startswith("id_"))
            return next((row for row in self.rows if row.id == key), None)
        raise AssertionError(sql)


def test_interpretations_count_attempts_and_release_abandoned_reservation(monkeypatch):
    monkeypatch.setattr(ai_quota, "set_tenant", lambda *_args: None)
    db, tenant = QuotaDB(), uuid4()
    options = dict(
        provider="test", model="test", tokens=4096, monthly_limit=20480, conversation_limit=20480
    )
    for i in range(5):
        reservation = ai_quota.reserve(db, tenant, f"request-{i:03}", "contact", **options)
        assert reservation is not None
        ai_quota.settle(db, tenant, reservation, 500, succeeded=True)
    assert ai_quota.reserve(db, tenant, "request-extra", "contact", **options) is None
    assert sum(row.used_tokens for row in db.rows) == 2500

    db = QuotaDB()
    options.update(monthly_limit=4096, conversation_limit=4096)
    assert ai_quota.reserve(db, tenant, "request-first", "contact", **options)
    assert ai_quota.reserve(db, tenant, "request-after", "contact", **options) is None
    db.now += timedelta(minutes=6)
    assert ai_quota.reserve(db, tenant, "request-first", "contact", **options) is None
    assert ai_quota.reserve(db, tenant, "request-after", "contact", **options)
    assert db.rows[0].status == "abandoned"
