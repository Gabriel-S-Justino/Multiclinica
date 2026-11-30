from uuid import uuid4

from backend import messaging_cli


def test_busy_worker_rotates_channels_and_refreshes_heartbeat_during_sleep(monkeypatch):
    clock = 1000.0
    pulses = []
    calls = []
    handlers = {}
    channels = [uuid4(), uuid4()]

    monkeypatch.setattr(messaging_cli.signal, "signal", lambda sig, fn: handlers.update({sig: fn}))
    monkeypatch.setattr(messaging_cli.time, "monotonic", lambda: clock)
    monkeypatch.setattr(messaging_cli, "active_channels", lambda _engine: channels)
    monkeypatch.setattr(messaging_cli, "heartbeat", lambda _engine: pulses.append(clock))
    monkeypatch.setattr(messaging_cli, "purge_expired", lambda _engine: {})

    def inbound(_engine, _settings, channel):
        nonlocal clock
        calls.append((channel, "inbound"))
        clock += 7
        return True

    def outbound(_engine, _settings, channel):
        nonlocal clock
        calls.append((channel, "outbound"))
        clock += 7
        return True

    slept = 0

    def sleep(seconds):
        nonlocal clock, slept
        clock += seconds
        slept += seconds
        if slept == 180:
            handlers[messaging_cli.signal.SIGTERM](None, None)

    monkeypatch.setattr(messaging_cli, "process_one", inbound)
    monkeypatch.setattr(messaging_cli, "send_one", outbound)
    monkeypatch.setattr(messaging_cli.time, "sleep", sleep)
    messaging_cli.run_worker(None, None, limit=10, interval=180)
    assert calls == [
        (channel, operation)
        for _ in range(10)
        for channel in channels
        for operation in ("inbound", "outbound")
    ]
    assert len(pulses) > 10
    assert max(later - earlier for earlier, later in zip(pulses, pulses[1:], strict=False)) <= 37
