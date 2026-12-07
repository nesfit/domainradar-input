"""Bounded read-only sampling from CESNET DomainRadar."""

from __future__ import annotations

import logging
import os
import random
import time
from collections.abc import Iterator
from contextlib import closing
from dataclasses import dataclass

import psycopg2
from psycopg2.extensions import parse_dsn

from feta_prefilter.domain import canonical_domain
from feta_prefilter.Sources.BaseSource import BaseSource

logger = logging.getLogger(__name__)
DEFAULT_DSN_ENV = "THOR_DOMAINRADAR_DSN"

_BOUNDS = """
SELECT (SELECT id FROM public.domain ORDER BY id ASC LIMIT 1),
       (SELECT id FROM public.domain ORDER BY id DESC LIMIT 1)
"""
_CANDIDATES = """
SELECT d.id, d.domain_name, d.aggregate_probability, d.last_update, i.last_seen
FROM public.domain AS d
JOIN public.domains_input AS i ON i.domain = d.domain_name
WHERE d.id = ANY(%s::bigint[])
  AND d.aggregate_probability >= 0 AND d.aggregate_probability < %s
  AND i.last_seen BETWEEN CURRENT_TIMESTAMP - %s * INTERVAL '1 hour'
                      AND CURRENT_TIMESTAMP
"""


@dataclass
class Sample:
    probes: int
    candidates: list[tuple[str, dict]]


class DomainRadarBenignSource(BaseSource):
    def __init__(
        self,
        *,
        dsn_env: str = DEFAULT_DSN_ENV,
        dry_run: bool = True,
        max_probability: float = 0.2,
        lookback_hours: int = 24,
        batch_size: int = 10,
        probe_limit: int = 512,
        poll_interval_s: int = 900,
        error_backoff_s: int = 900,
        connect_timeout_s: int = 3,
        statement_timeout_ms: int = 1500,
    ) -> None:
        if not isinstance(dry_run, bool):
            raise ValueError("dry_run must be a boolean")
        if not 0 < max_probability <= 1:
            raise ValueError("max_probability must be in (0, 1]")
        if not 1 <= batch_size <= min(probe_limit, 100):
            raise ValueError("batch_size must be 1..100 and at most probe_limit")
        if not 1 <= probe_limit <= 2048 or not 1 <= lookback_hours <= 168:
            raise ValueError("probe_limit must be 1..2048 and lookback_hours 1..168")
        if min(poll_interval_s, error_backoff_s) < 60:
            raise ValueError("poll and error backoff must be at least 60 seconds")
        if not 2 <= connect_timeout_s <= 5 or not 1 <= statement_timeout_ms <= 3000:
            raise ValueError("database timeouts exceed supported bounds")
        self.dsn_env = dsn_env
        self.dry_run = dry_run
        self.max_probability = max_probability
        self.lookback_hours = lookback_hours
        self.batch_size = batch_size
        self.probe_limit = probe_limit
        self.poll_interval_s = poll_interval_s
        self.error_backoff_s = error_backoff_s
        self.connect_timeout_s = connect_timeout_s
        self.statement_timeout_ms = statement_timeout_ms
        self._next_poll = 0.0
        self._rng = random.Random()

    def _connection_options(self) -> dict:
        value = os.environ.get(self.dsn_env)
        if not value:
            raise ValueError("DomainRadar DSN is not configured")
        try:
            options = parse_dsn(value)
        except psycopg2.Error:
            raise ValueError("Invalid DomainRadar DSN") from None
        # The DSN is nonsecret. No alternate host/service, options, or inline
        # password can silently override the read-only, time-bounded connection.
        supported = {
            "host",
            "hostaddr",
            "port",
            "dbname",
            "user",
            "sslmode",
            "sslrootcert",
            "passfile",
            "connect_timeout",
        }
        if (
            options.keys() - supported
            or not options.get("host")
            or not options.get("dbname")
            or not options.get("user")
        ):
            raise ValueError("Unsupported or incomplete DomainRadar DSN")
        if any("," in options.get(key, "") for key in ("host", "hostaddr", "port")):
            raise ValueError("DomainRadar DSN must point to a single endpoint")
        options.setdefault("sslmode", "verify-full")
        if options["sslmode"] not in {"verify-full", "disable"}:
            raise ValueError("DomainRadar requires verify-full or explicit disable")
        options.update(
            connect_timeout=self.connect_timeout_s,
            application_name="thor-domainradar-sampler",
            options=f"-c statement_timeout={self.statement_timeout_ms} -c lock_timeout={self.statement_timeout_ms}",
            gssencmode="disable",  # No implicit authentication/transport fallback.
        )
        return options

    def sample(self) -> Sample:
        """One bounded read, without any loader output or source state changes."""
        with closing(psycopg2.connect(**self._connection_options())) as connection:
            connection.set_session(readonly=True, isolation_level="REPEATABLE READ")
            with connection.cursor() as cursor:
                cursor.execute(_BOUNDS)
                first, last = cursor.fetchone()
                if first is None:
                    return Sample(0, [])
                probe_ids = self._rng.sample(
                    range(first, last + 1), min(self.probe_limit, last - first + 1)
                )
                cursor.execute(
                    _CANDIDATES, (probe_ids, self.max_probability, self.lookback_hours)
                )
                rows = cursor.fetchall()
        # The indexed reads are bounded by probe IDs. Shuffle before applying the
        # output cap, so the physical query order does not bias the sample.
        self._rng.shuffle(rows)
        candidates: list[tuple[str, dict]] = []
        seen: set[str] = set()
        for domain_id, raw_domain, probability, analysis_time, sighting_time in rows:
            domain = canonical_domain(raw_domain)
            if not domain or domain in seen:
                continue
            seen.add(domain)
            candidates.append(
                (
                    domain,
                    {
                        "sourceType": "domainradar",
                        "sourceId": "domainradar:cesnet",
                        "externalId": str(domain_id),
                        "declaredClass": "benign",
                        "context": {
                            "sourceLastSeen": sighting_time.isoformat(),
                            "analysisTime": analysis_time.isoformat(),
                            "aggregateProbability": float(probability),
                        },
                    },
                )
            )
            if len(candidates) >= self.batch_size:
                break
        return Sample(len(probe_ids), candidates)

    def collect(self) -> Iterator[str]:
        for domain, _ in self.collect_with_origin():
            yield domain

    def collect_with_origin(self) -> Iterator[tuple[str, dict]]:
        if time.monotonic() < self._next_poll:
            return
        try:
            result = self.sample()
        except Exception as exc:
            self._next_poll = time.monotonic() + self.error_backoff_s
            # Driver messages can contain connection details. Never log the exception text.
            logger.warning("DomainRadar sampler read failed (%s)", type(exc).__name__)
            return
        self._next_poll = time.monotonic() + self.poll_interval_s
        logger.info(
            "DomainRadar sampler: dry_run=%s probes=%d candidates=%d",
            self.dry_run,
            result.probes,
            len(result.candidates),
        )
        if not self.dry_run:
            yield from result.candidates
