"""Rate-limited, checkpointed reads from CESNET DomainRadar."""

from __future__ import annotations

import json
import logging
import os
import tempfile
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

import psycopg2
from psycopg2.extensions import parse_dsn

from feta_prefilter.domain import canonical_domain
from feta_prefilter.Sources.BaseSource import BaseSource

logger = logging.getLogger(__name__)
DEFAULT_DSN_ENV = "THOR_DOMAINRADAR_DSN"

# Fail closed until an operator has verified and explicitly provided a usable
# B-tree. A timed-out unindexed query is not an acceptable polling strategy.
_INDEX_READY = """
SELECT EXISTS (
 SELECT FROM pg_catalog.pg_index i
 JOIN pg_catalog.pg_class c ON c.oid = i.indexrelid
 JOIN pg_catalog.pg_am a ON a.oid = c.relam
 WHERE i.indrelid = 'public.domains_input'::regclass
   AND i.indisvalid AND i.indisready AND i.indnkeyatts >= 2
   AND i.indpred IS NULL AND a.amname = 'btree'
   AND pg_catalog.pg_get_indexdef(i.indexrelid, 1, true) = 'last_seen'
   AND pg_catalog.pg_get_indexdef(i.indexrelid, 2, true) = 'domain'
   AND i.indoption[0] = i.indoption[1]
)
"""
# An equality on the LATERAL parameter alone picked the production trigram GiST
# index. A point range uses B-tree ordering; the join still checks exact equality.
_PAGE = """
WITH sightings AS MATERIALIZED (
 SELECT i.domain, i.last_seen
 FROM public.domains_input AS i
 WHERE i.last_seen >= %s AND i.last_seen < %s {after}
 ORDER BY i.last_seen, i.domain
 LIMIT %s
)
SELECT s.domain, s.last_seen, d.id, d.aggregate_probability, d.last_update
FROM sightings s
LEFT JOIN LATERAL (
 SELECT id, domain_name, aggregate_probability, last_update
 FROM public.domain
 WHERE domain_name >= s.domain AND domain_name <= s.domain
 ORDER BY domain_name
 LIMIT 1
) d ON d.domain_name = s.domain
ORDER BY s.last_seen, s.domain
"""


class RequiredIndexMissing(RuntimeError):
    """The production query has no safe index and was not run."""


@dataclass(frozen=True)
class Window:
    start: datetime
    end: datetime | None = None
    cursor: tuple[datetime, str] | None = None


@dataclass
class Page:
    scanned: int
    candidates: list[tuple[str, dict]]
    next_window: Window


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def load_window(path: Path) -> Window:
    def parse(value):
        result = datetime.fromisoformat(value)
        if result.tzinfo is None:
            raise ValueError("Missing timezone")
        return result

    raw = json.loads(path.read_text())
    if raw["version"] != 1:
        raise ValueError("Unsupported DomainRadar checkpoint")
    start = parse(raw["start"])
    end = parse(raw["end"]) if raw["end"] is not None else None
    saved = raw["cursor"]
    cursor = (parse(saved[0]), saved[1]) if saved is not None else None
    if end is not None and end <= start:
        raise ValueError("Invalid DomainRadar checkpoint range")
    if cursor is not None and (
        end is None or not start <= cursor[0] < end or not isinstance(cursor[1], str)
    ):
        raise ValueError("Invalid DomainRadar checkpoint cursor")
    return Window(start, end, cursor)


def save_window(path: Path, window: Window) -> None:
    # Preserve the old checkpoint until the replacement is complete.
    fd, temp = tempfile.mkstemp(prefix=".domainradar-sampler-", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(
                {
                    "version": 1,
                    "start": window.start.isoformat(),
                    "end": window.end.isoformat() if window.end else None,
                    "cursor": (
                        [window.cursor[0].isoformat(), window.cursor[1]]
                        if window.cursor
                        else None
                    ),
                },
                stream,
            )
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
        with closing_dir(path.parent) as directory:
            os.fsync(directory)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


@contextmanager
def closing_dir(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        yield fd
    finally:
        os.close(fd)


class DomainRadarBenignSource(BaseSource):
    def __init__(
        self,
        *,
        dsn_env: str = DEFAULT_DSN_ENV,
        dry_run: bool = True,
        state_path: str | None = None,
        max_probability: float = 0.2,
        initial_lookback_minutes: int = 0,
        window_minutes: int = 15,
        batch_size: int = 10,
        page_size: int = 128,
        poll_interval_s: int = 900,
        error_backoff_s: int = 900,
        connect_timeout_s: int = 3,
        statement_timeout_ms: int = 1500,
    ) -> None:
        if not isinstance(dry_run, bool):
            raise ValueError("dry_run must be a boolean")
        if not dry_run and (not state_path or not Path(state_path).is_absolute()):
            raise ValueError(
                "Active DomainRadar source requires an absolute durable state_path"
            )
        if not 0 < max_probability <= 1:
            raise ValueError("max_probability must be in (0, 1]")
        if not 1 <= batch_size <= min(page_size, 250) or not 1 <= page_size <= 2048:
            raise ValueError("batch_size must be 1..250 and at most page_size (1..2048)")
        if not 0 <= initial_lookback_minutes <= 10080 or not 1 <= window_minutes <= 60:
            raise ValueError(
                "Initial lookback must be 0..10080 min; window must be 1..60 min"
            )
        if min(poll_interval_s, error_backoff_s) < 60:
            raise ValueError("poll and error backoff must be at least 60 seconds")
        if not 2 <= connect_timeout_s <= 5 or not 1 <= statement_timeout_ms <= 3000:
            raise ValueError("database timeouts exceed supported bounds")
        self.dsn_env = dsn_env
        self.dry_run = dry_run
        self.state_path = Path(state_path) if state_path else None
        self.max_probability = max_probability
        self.initial_lookback = timedelta(minutes=initial_lookback_minutes)
        self.window_size = timedelta(minutes=window_minutes)
        self.batch_size = batch_size
        self.page_size = page_size
        self.poll_interval_s = poll_interval_s
        self.error_backoff_s = error_backoff_s
        self.connect_timeout_s = connect_timeout_s
        self.statement_timeout_ms = statement_timeout_ms
        self._next_poll = 0.0
        self.pending_page: Page | None = None
        self._active_window: Window | None = None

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

    def _read_rows(self, window: Window) -> list:
        after = "AND (i.last_seen, i.domain) > (%s, %s)" if window.cursor else ""
        params = (window.start, window.end, *(window.cursor or ()), self.page_size + 1)
        with closing(psycopg2.connect(**self._connection_options())) as connection:
            connection.set_session(readonly=True, isolation_level="REPEATABLE READ")
            with connection.cursor() as cursor:
                cursor.execute(_INDEX_READY)
                if cursor.fetchone() != (True,):
                    raise RequiredIndexMissing()
                cursor.execute(_PAGE.format(after=after), params)
                return cursor.fetchall()

    def sample(self, window: Window | None = None) -> Page:
        """One bounded page; no checkpoint or pipeline writes here."""
        if window is None:
            now = _utcnow()
            window = Window(now - self.window_size, now)
        if window.end is None or window.end <= window.start:
            raise ValueError("Sampling requires a closed, nonempty window")
        rows = self._read_rows(window)
        candidates: list[tuple[str, dict]] = []
        seen: set[str] = set()
        cursor = window.cursor
        scanned = 0
        for raw_domain, sighting_time, domain_id, probability, analysis_time in rows[
            : self.page_size
        ]:
            scanned += 1
            cursor = (sighting_time, raw_domain)
            if (
                domain_id is None
                or probability is None
                or not 0 <= probability < self.max_probability
            ):
                continue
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
        next_window = (
            Window(window.start, window.end, cursor)
            if scanned < len(rows)
            else Window(window.end)
        )
        return Page(scanned, candidates, next_window)

    def collect(self) -> Iterator[str]:
        for domain, _ in self.collect_with_origin():
            yield domain

    def _load_or_start(self, now: datetime) -> Window:
        if self._active_window is not None:
            return self._active_window
        assert self.state_path is not None
        try:
            self._active_window = load_window(self.state_path)
        except FileNotFoundError:
            initial = Window(now - self.initial_lookback)
            save_window(self.state_path, initial)
            self._active_window = initial
        return self._active_window

    def collect_with_origin(self) -> Iterator[tuple[str, dict]]:
        if self.pending_page is not None or time.monotonic() < self._next_poll:
            return
        try:
            if self.dry_run:
                result = self.sample()
            else:
                now = _utcnow()
                state = self._load_or_start(now)
                if state.end is None:
                    if state.start >= now:
                        self._next_poll = time.monotonic() + self.poll_interval_s
                        return
                    state = Window(
                        state.start, min(now, state.start + self.window_size)
                    )
                result = self.sample(state)
        except Exception as exc:
            self._next_poll = time.monotonic() + self.error_backoff_s
            logger.warning("DomainRadar sampler read failed (%s)", type(exc).__name__)
            return
        self._next_poll = time.monotonic() + self.poll_interval_s
        logger.info(
            "DomainRadar sampler: dry_run=%s scanned=%d candidates=%d backlog_min=%d page_remaining=%s",
            self.dry_run,
            result.scanned,
            len(result.candidates),
            max(0, int((_utcnow() - result.next_window.start).total_seconds() // 60)),
            result.next_window.end is not None,
        )
        if not self.dry_run:
            self.pending_page = result
            yield from result.candidates

    def acknowledge(self, committed: bool) -> None:
        pending, self.pending_page = self.pending_page, None
        if pending is None:
            return
        if committed:
            try:
                assert self.state_path is not None
                save_window(self.state_path, pending.next_window)
            except OSError as exc:
                logger.warning(
                    "DomainRadar sampler checkpoint write failed (%s)",
                    type(exc).__name__,
                )
            else:
                self._active_window = pending.next_window
                return
        self._next_poll = time.monotonic() + self.error_backoff_s
