from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.application.ai_quota import reserve, settle
from backend.infrastructure.messaging_models import AIUsage


def test_atomic_monthly_quota_and_idempotent_settlement(foundation):
    _, admin, ids, _, client = foundation
    engine = client.app.state.engine

    def attempt(index):
        with Session(engine) as db, db.begin():
            return reserve(
                db,
                ids["tenant"],
                f"test-request-{index}",
                "test-conversation",
                provider="synthetic",
                model="fixture",
                tokens=30,
                monthly_limit=100,
                conversation_limit=100,
            )

    with ThreadPoolExecutor(max_workers=10) as pool:
        results = list(pool.map(attempt, range(20)))
    winners = [item for item in results if item]
    assert len(winners) == 3
    with Session(engine) as db, db.begin():
        settle(db, ids["tenant"], winners[0], 20, succeeded=True)
        settle(db, ids["tenant"], winners[0], 20, succeeded=True)
        with pytest.raises(ValueError):
            settle(db, ids["tenant"], winners[0], 21, succeeded=True)
    with Session(admin) as db:
        rows = list(db.scalars(select(AIUsage)))
        assert sum(row.reserved_tokens for row in rows) == 90
        assert sum(row.used_tokens for row in rows) == 20


def test_quota_replay_and_tenant_isolation(foundation):
    _, _, ids, _, client = foundation
    engine = client.app.state.engine
    key = uuid4().hex
    args = dict(
        provider="synthetic", model="fixture", tokens=10, monthly_limit=100, conversation_limit=50
    )
    with Session(engine) as db, db.begin():
        item = reserve(db, ids["tenant"], key, "opaque", **args)
        assert item is not None
        assert reserve(db, ids["tenant"], key, "opaque", **args) is None
        with pytest.raises(ValueError):
            reserve(db, ids["tenant"], key, "different", **args)
        with pytest.raises(ValueError):
            settle(db, ids["other_tenant"], item, 5, succeeded=True)


def test_abandoned_reservation_is_released_but_cannot_be_replayed(foundation):
    _, admin, ids, _, client = foundation
    engine = client.app.state.engine
    args = dict(
        provider="synthetic",
        model="fixture",
        tokens=4096,
        monthly_limit=4096,
        conversation_limit=4096,
    )
    key = uuid4().hex
    with Session(engine) as db, db.begin():
        item = reserve(db, ids["tenant"], key, "contact", **args)
        assert item is not None
    with Session(admin) as db, db.begin():
        db.get(AIUsage, item).created_at = datetime.now(UTC) - timedelta(minutes=6)
    with Session(engine) as db, db.begin():
        assert reserve(db, ids["tenant"], key, "contact", **args) is None
        assert reserve(db, ids["tenant"], uuid4().hex, "contact", **args) is not None
        with pytest.raises(ValueError):
            settle(db, ids["tenant"], item, 1, succeeded=True)


def test_low_token_calls_still_obey_interpretation_limit(foundation):
    _, _, ids, _, client = foundation
    args = dict(
        provider="synthetic",
        model="fixture",
        tokens=4096,
        monthly_limit=20480,
        conversation_limit=20480,
    )
    with Session(client.app.state.engine) as db, db.begin():
        for _ in range(5):
            item = reserve(db, ids["tenant"], uuid4().hex, "contact", **args)
            assert item is not None
            settle(db, ids["tenant"], item, 500, succeeded=True)
        assert reserve(db, ids["tenant"], uuid4().hex, "contact", **args) is None


def test_provider_cooldown_does_not_reserve_more_attempts(foundation):
    _, _, ids, _, client = foundation
    tenant = ids["tenant"]
    args = dict(
        provider="synthetic",
        model="fixture",
        tokens=4096,
        monthly_limit=40960,
        conversation_limit=40960,
    )
    with Session(client.app.state.engine) as db, db.begin():
        for _ in range(3):
            item = reserve(db, tenant, uuid4().hex, "contact", config_version=1, **args)
            assert item is not None
            settle(db, tenant, item, 0, succeeded=False, provider_error="timeout")
        assert reserve(db, tenant, uuid4().hex, "contact", config_version=1, **args) is None
        assert reserve(db, tenant, uuid4().hex, "contact", config_version=2, **args) is not None
