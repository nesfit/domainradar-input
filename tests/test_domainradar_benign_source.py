import importlib
import logging
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, Mock

import pytest

from feta_prefilter.Sources import source_classes
from feta_prefilter.Sources.DomainRadarBenignSource import (
    DomainRadarBenignSource,
    Page,
    RequiredIndexMissing,
    Window,
    load_window,
    save_window,
)
from feta_prefilter.main import collect_origins, deliver_and_checkpoint
from feta_prefilter.Outputs.PostgresOutput import PostgresOutput
from feta_prefilter.origins import normalize_origin


def test_passfile_is_used_without_password(monkeypatch):
    monkeypatch.setenv(
        "THOR_DOMAINRADAR_DSN",
        "host=var.example port=13110 dbname=domainradar user=reader "
        "sslmode=disable passfile=/run/secrets/domainradar",
    )
    kwargs = DomainRadarBenignSource()._connection_options()
    assert kwargs["passfile"] == "/run/secrets/domainradar"
    assert kwargs["sslmode"] == "disable"
    assert "password" not in kwargs
    monkeypatch.setenv("THOR_DOMAINRADAR_DSN", "host=db dbname=dr user=reader")
    assert DomainRadarBenignSource()._connection_options()["sslmode"] == "verify-full"


@pytest.mark.parametrize("extra", ["password=secret", "sslmode=prefer", "service=wild"])
def test_dsn_disallows_secrets_and_implicit_fallback(monkeypatch, extra):
    monkeypatch.setenv("THOR_DOMAINRADAR_DSN", f"host=db dbname=dr user=reader {extra}")
    with pytest.raises(ValueError) as err:
        DomainRadarBenignSource()._connection_options()
    assert "secret" not in str(err.value)


NOW = datetime(2026, 12, 7, 9, tzinfo=timezone.utc)
START = NOW - timedelta(minutes=15)
OLD_SCORE = NOW - timedelta(days=70)


def row(name, score=0.1, sighting=START, domain_id=10):
    return name, sighting, domain_id, score, OLD_SCORE


def test_preserves_old_scores_and_pages_tied_sightings(monkeypatch):
    s = DomainRadarBenignSource(page_size=2, batch_size=1)
    first = Window(START, NOW)
    monkeypatch.setattr(
        s,
        "_read_rows",
        lambda _: [
            row("a.test", -1),
            row("b.test"),
            row("c.test", 0, domain_id=11),
        ],
    )
    page = s.sample(first)
    assert page.scanned == 2
    assert page.next_window == Window(START, NOW, (START, "b.test"))
    name, origin = page.candidates[0]
    assert name == "b.test"
    assert normalize_origin(origin)["sourceType"] == "domainradar"
    assert origin["declaredClass"] == "benign"
    assert origin["context"]["analysisTime"] == OLD_SCORE.isoformat()
    assert origin["context"]["sourceLastSeen"] == START.isoformat()


def test_preserves_tail_when_cap_hit_and_skips_missing_or_high_scores(monkeypatch):
    s = DomainRadarBenignSource(page_size=5, batch_size=1)
    monkeypatch.setattr(
        s,
        "_read_rows",
        lambda _: [
            row("a.test", None),
            row("b.test", 0.2),
            row("c.test", float("nan")),
            row("d.test", 0),
            row("e.test", 0.1),
        ],
    )
    page = s.sample(Window(START, NOW))
    assert page.next_window == Window(START, NOW, (START, "d.test"))
    assert [name for name, _ in page.candidates] == ["d.test"]


def test_bounded_query_uses_readonly_and_composite_cursor(monkeypatch):
    monkeypatch.setenv("THOR_DOMAINRADAR_DSN", "host=db dbname=dr user=reader")
    db = MagicMock()
    cursor = db.cursor.return_value.__enter__.return_value
    cursor.fetchone.return_value = (True,)
    cursor.fetchall.return_value = []
    monkeypatch.setattr("psycopg2.connect", lambda **_: db)
    s = DomainRadarBenignSource()
    result = s.sample(Window(START, NOW, (START, "a.test")))
    db.set_session.assert_called_once_with(
        readonly=True, isolation_level="REPEATABLE READ"
    )
    db.close.assert_called_once()
    query, params = cursor.execute.call_args.args
    assert "(i.last_seen, i.domain) >" in query
    assert "i.last_seen < %s" in query
    assert "domain_name >= s.domain AND domain_name <= s.domain" in query
    assert "ON d.domain_name = s.domain" in query
    assert params == (START, NOW, START, "a.test", 129)
    assert result == Page(0, [], Window(NOW))


def test_missing_index_stops_before_touching_candidate_rows(monkeypatch):
    monkeypatch.setenv("THOR_DOMAINRADAR_DSN", "host=db dbname=dr user=reader")
    db = MagicMock()
    cursor = db.cursor.return_value.__enter__.return_value
    cursor.fetchone.return_value = (False,)
    monkeypatch.setattr("psycopg2.connect", lambda **_: db)
    with pytest.raises(RequiredIndexMissing):
        DomainRadarBenignSource().sample()
    assert cursor.execute.call_count == 1


def test_no_backfill_on_first_active_tick_and_no_checkpoint_in_dry_mode(
    monkeypatch, tmp_path
):
    module = importlib.import_module("feta_prefilter.Sources.DomainRadarBenignSource")
    monkeypatch.setattr(module, "_utcnow", lambda: NOW)
    path = tmp_path / "state.json"
    assert source_classes["DomainRadarBenignSource"] is DomainRadarBenignSource
    dry = DomainRadarBenignSource(state_path=str(path))
    dry.sample = Mock(return_value=Page(0, [], Window(NOW)))
    assert list(dry.collect_with_origin()) == []
    dry.sample.assert_called_once_with()
    assert not path.exists()
    active = DomainRadarBenignSource(dry_run=False, state_path=str(path))
    active.sample = Mock()
    assert list(active.collect_with_origin()) == []
    active.sample.assert_not_called()
    assert load_window(path) == Window(NOW)


def test_failed_receipt_replays_then_success_persists_page_and_empty_window(
    monkeypatch, tmp_path
):
    module = importlib.import_module("feta_prefilter.Sources.DomainRadarBenignSource")
    monkeypatch.setattr(module, "_utcnow", lambda: NOW)
    path = tmp_path / "state.json"
    save_window(path, Window(START))
    source = DomainRadarBenignSource(dry_run=False, state_path=str(path))
    partial = Window(START, NOW, (START, "a.test"))
    source.sample = Mock(return_value=Page(1, [("a.test", {})], partial))
    receipt = PostgresOutput("db", 5432, "writer", "fake", "thor")
    receipt.output_with_receipt = Mock(return_value=(["a.test"], False))
    outgoing = [{"domain": "a.test"}]
    assert list(source.collect_with_origin()) == [("a.test", {})]
    deliver_and_checkpoint([source], [receipt], outgoing)
    assert load_window(path) == Window(START)
    source._next_poll = 0
    receipt.output_with_receipt.return_value = (["a.test"], True)
    list(source.collect_with_origin())
    deliver_and_checkpoint([source], [receipt], outgoing)
    assert load_window(path) == partial
    assert path.stat().st_mode & 0o777 == 0o600
    restarted = DomainRadarBenignSource(dry_run=False, state_path=str(path))
    restarted.sample = Mock(return_value=Page(0, [], Window(NOW)))
    list(restarted.collect_with_origin())
    restarted.sample.assert_called_once_with(partial)
    deliver_and_checkpoint([restarted], [receipt], [])
    assert load_window(path) == Window(NOW)


def test_non_postgres_output_cannot_advance_state(tmp_path):
    path = tmp_path / "state.json"
    source = DomainRadarBenignSource(dry_run=False, state_path=str(path))
    source.pending_page = Page(1, [("a.test", {})], Window(NOW))
    deliver_and_checkpoint([source], [Mock()], [{"domain": "a.test"}])
    assert not path.exists()


def test_commit_failure_never_returns_receipt(monkeypatch):
    db = MagicMock()
    db.__enter__.return_value.cursor.return_value.__enter__.return_value.fetchall.return_value = [
        ("a.test", None)
    ]
    db.__exit__.side_effect = RuntimeError("commit failed")
    monkeypatch.setattr("psycopg2.connect", lambda **_: db)
    pg = PostgresOutput("db", 5432, "writer", "fake", "thor")
    assert pg.output_with_receipt([{"domain": "a.test", "f_results": {}}]) == (
        [],
        False,
    )


def test_dr_failure_does_not_break_other_sources_or_leak_details(monkeypatch, caplog):
    bad = DomainRadarBenignSource()
    calls = []

    def fail():
        calls.append(True)
        raise RuntimeError("private connection details")

    monkeypatch.setattr(bad, "sample", fail)
    good = MagicMock()
    good.collect_with_origin.return_value = [("misp.test", {"sourceId": "misp"})]
    with caplog.at_level(logging.WARNING):
        assert "misp.test" in collect_origins([bad, good])
        assert "misp.test" in collect_origins([bad, good])
    assert len(calls) == 1
    assert (
        "RuntimeError" in caplog.text
        and "private connection details" not in caplog.text
    )


def test_hundred_domain_cap_replays_and_keeps_tail_after_restart(monkeypatch, tmp_path):
    module = importlib.import_module("feta_prefilter.Sources.DomainRadarBenignSource")
    monkeypatch.setattr(module, "_utcnow", lambda: NOW)
    path = tmp_path / "state.json"
    save_window(path, Window(START))
    # One timestamp across the whole page exercises the stable tie-breaker.
    rows = [
        row(f"{i:03}.test", 0.1 if i < 112 else -1, domain_id=i + 1) for i in range(150)
    ]

    def start():
        s = DomainRadarBenignSource(
            dry_run=False,
            state_path=str(path),
            batch_size=100,
            page_size=150,
            poll_interval_s=60,
        )
        s._read_rows = lambda window: [
            item
            for item in rows
            if window.cursor is None or (item[1], item[0]) > window.cursor
        ]
        return s

    failed = start()
    first = list(failed.collect_with_origin())
    assert len(first) == 100
    failed.acknowledge(False)
    assert load_window(path) == Window(START)
    retry = start()
    assert list(retry.collect_with_origin()) == first
    retry.acknowledge(True)
    assert load_window(path).cursor == (START, "099.test")
    resumed = start()
    tail = list(resumed.collect_with_origin())
    assert [name for name, _ in tail] == [f"{i:03}.test" for i in range(100, 112)]
    resumed.acknowledge(True)
    assert load_window(path) == Window(NOW)


def test_tuned_sampler_caps_and_keeps_cursor_on_last_emitted(monkeypatch):
    s = DomainRadarBenignSource(batch_size=250, page_size=2048, poll_interval_s=60)
    monkeypatch.setattr(s, "_read_rows", lambda _: [row(f"d{i:04d}.test", domain_id=i) for i in range(2049)])
    page = s.sample(Window(START, NOW))
    assert page.scanned == len(page.candidates) == 250
    assert page.next_window == Window(START, NOW, (START, "d0249.test"))
    with pytest.raises(ValueError):
        DomainRadarBenignSource(batch_size=251, page_size=2048)
    with pytest.raises(ValueError):
        DomainRadarBenignSource(batch_size=250, page_size=3073)


def test_larger_read_page_preserves_the_unread_probe_row(monkeypatch):
    s = DomainRadarBenignSource(batch_size=100, page_size=3072)
    rows = [
        row(f"d{i:04d}.test", 0.1 if i == 2500 else None)
        for i in range(3073)
    ]
    monkeypatch.setattr(s, "_read_rows", lambda _: rows)
    page = s.sample(Window(START, NOW))
    assert page.scanned == 3072
    assert [name for name, _ in page.candidates] == ["d2500.test"]
    assert page.next_window == Window(START, NOW, (START, "d3071.test"))
