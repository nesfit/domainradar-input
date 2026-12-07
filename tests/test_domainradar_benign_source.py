import logging
from datetime import datetime, timezone
from unittest.mock import MagicMock

import pytest

from feta_prefilter.Sources import source_classes
from feta_prefilter.Sources.DomainRadarBenignSource import (
    DomainRadarBenignSource,
    Sample,
)
from feta_prefilter.main import collect_origins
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


def test_sampling_bounded_readonly_and_preserves_provenance(monkeypatch):
    monkeypatch.setenv("THOR_DOMAINRADAR_DSN", "host=db dbname=dr user=reader")
    db = MagicMock()
    cursor = db.cursor.return_value.__enter__.return_value
    cursor.fetchone.return_value = (1, 1_000_000_000)
    analysed = datetime(2026, 12, 6, 22, tzinfo=timezone.utc)
    seen = datetime(2026, 12, 7, 9, tzinfo=timezone.utc)
    cursor.fetchall.return_value = [
        (210, "Example.TEST.", 0.1, analysed, seen),
        (211, "example.test", 0, analysed, seen),
    ]
    monkeypatch.setattr("psycopg2.connect", lambda **_: db)
    source = DomainRadarBenignSource(probe_limit=32)
    result = source.sample()
    db.set_session.assert_called_once_with(
        readonly=True, isolation_level="REPEATABLE READ"
    )
    db.close.assert_called_once()
    query, (ids, cutoff, hours) = cursor.execute.call_args.args
    assert len(set(ids)) == result.probes == 32
    assert cutoff == 0.2 and hours == 24
    assert "i.last_seen BETWEEN" in query
    assert "aggregate_probability >= 0" in query
    assert "aggregate_probability < %s" in query
    assert len(result.candidates) == 1
    domain, raw_origin = result.candidates[0]
    assert domain == "example.test"
    assert raw_origin["context"]["sourceLastSeen"] == seen.isoformat()
    assert raw_origin["context"]["analysisTime"] == analysed.isoformat()
    assert normalize_origin(raw_origin)["sourceType"] == "domainradar"
    assert normalize_origin(raw_origin)["declaredClass"] == "benign"


def test_empty_source_skips_probe_query(monkeypatch):
    monkeypatch.setenv("THOR_DOMAINRADAR_DSN", "host=db dbname=dr user=reader")
    db = MagicMock()
    cursor = db.cursor.return_value.__enter__.return_value
    cursor.fetchone.return_value = (None, None)
    monkeypatch.setattr("psycopg2.connect", lambda **_: db)
    assert DomainRadarBenignSource().sample() == Sample(0, [])
    assert cursor.execute.call_count == 1


def test_only_active_source_emits_and_respects_cadence(monkeypatch):
    assert source_classes["DomainRadarBenignSource"] is DomainRadarBenignSource
    result = Sample(
        2,
        [
            (
                "example.test",
                {
                    "sourceType": "domainradar",
                    "sourceId": "domainradar:cesnet",
                    "externalId": "2",
                },
            )
        ],
    )
    dry = DomainRadarBenignSource()
    run = DomainRadarBenignSource(dry_run=False)
    monkeypatch.setattr(dry, "sample", lambda: result)
    monkeypatch.setattr(run, "sample", lambda: result)
    assert list(dry.collect_with_origin()) == []
    assert list(run.collect_with_origin()) == result.candidates
    assert list(run.collect_with_origin()) == []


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
