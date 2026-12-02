import logging
import time
from collections.abc import Iterator
from datetime import datetime, timedelta

from feta_prefilter.domain import host_from_url
from feta_prefilter.origins import (
    event_feed,
    normalize_declared_class,
    normalize_tags,
    normalize_threat_type,
)
from feta_prefilter.Sources.BaseSource import BaseSource
from feta_prefilter.utils import misp_client

logger = logging.getLogger(__name__)

# The main loop runs about twice per second. Querying MISP on every iteration is
# pointless (the feeds publish in bursts) and a restSearch is the heaviest thing this
# loader does to that instance.
DEFAULT_POLL_INTERVAL_S = 5.0

# A restSearch against a degraded instance ends in an nginx 504 after ~60 s; without a
# timeout one stalled query blocks the whole collect loop. A failing instance is also
# not retried on the next iteration - it gets a break before the next attempt.
DEFAULT_TIMEOUT_S = 30.0
DEFAULT_ERROR_BACKOFF_S = 60.0

# One page of attributes with their event context; a window usually fits in the first
# page, so pagination only costs requests when there is actually more data. Without it a
# busy window silently loses everything past the first page - domains and their origins.
PAGE_SIZE = 1000
MAX_PAGES = 50


class MISPSource(BaseSource):
    def __init__(
        self,
        misp_url: str,
        misp_key: str,
        misp_feed_eventids: list[int],
        misp_ssl: bool | str = True,
        poll_interval_s: float = DEFAULT_POLL_INTERVAL_S,
        misp_timeout_s: float = DEFAULT_TIMEOUT_S,
        error_backoff_s: float = DEFAULT_ERROR_BACKOFF_S,
    ):
        self.misp_url = misp_url
        self.misp = misp_client(misp_url, misp_key, misp_ssl, timeout=misp_timeout_s)
        self.misp_feed_eventids = misp_feed_eventids
        self.poll_interval_s = poll_interval_s
        self.error_backoff_s = error_backoff_s
        self.last_timestamp = datetime.now() - timedelta(days=1)
        self._next_poll = 0.0
        self._identity_cache: dict | None = None

    def collect(self) -> Iterator[str]:
        for domain, _origin in self.collect_with_origin():
            yield domain

    def collect_with_origin(self) -> Iterator[tuple[str, dict | None]]:
        """Yield ``(domain, origin)`` per attribute, with the event as context."""
        for record in self._fetch_attributes():
            attribute = record["Attribute"]
            domain, origin_url = _domain_from_attribute(attribute)
            if not domain:
                continue
            yield domain, self._build_origin(attribute, record.get("Event"), origin_url)

    # --- MISP access ---------------------------------------------------------------

    def _fetch_attributes(self) -> list[dict]:
        if time.monotonic() < self._next_poll:
            return []
        self._next_poll = time.monotonic() + self.poll_interval_s

        # Close the window before the request instead of after it: attributes published
        # while the search runs would otherwise get a timestamp older than
        # last_timestamp and never be fetched. The overlap is harmless, main() collects
        # the domains into a dict anyway.
        window_start, self.last_timestamp = self.last_timestamp, datetime.now()
        records: list[dict] = []
        try:
            for page in range(1, MAX_PAGES + 1):
                payload = self.misp.search(
                    controller="attributes",
                    to_ids=True,
                    eventid=self.misp_feed_eventids,
                    timestamp=window_start,
                    includeContext=1,
                    limit=PAGE_SIZE,
                    page=page,
                    pythonify=False,
                )
                batch = list(_attribute_records(payload))
                records.extend(batch)
                if len(batch) < PAGE_SIZE:
                    break
            else:
                # Completeness is unknown after a full final page. The error
                # path retains the original watermark and backs off instead of
                # silently discarding the remainder of this window.
                raise RuntimeError(
                    f"MISP window reached the {MAX_PAGES}-page limit; "
                    "watermark retained for retry"
                )
        except Exception:
            # keep the window open so the next attempt covers what this one missed
            self.last_timestamp = window_start
            self._next_poll = time.monotonic() + self.error_backoff_s
            raise

        return records

    # --- origin --------------------------------------------------------------------

    def _identity(self) -> dict:
        """Source identity and per-feed declarations from the ``origin`` config block.

        The block declares the instance (``sourceId``/``sourceUrl``), a default
        ``class`` for everything the instance yields, and per feed either a declaration
        (``feeds`` keyed by MISP event id: name, class, threatType) or a pinned ``feed``
        for a source that already points at one feed.
        """
        if self._identity_cache is not None:
            return self._identity_cache

        origin = self.origin if isinstance(self.origin, dict) else {}
        host = host_from_url(self.misp_url) or "unknown"
        instance = str(origin.get("sourceId") or f"misp:{host}").strip()
        source_class = normalize_declared_class(origin.get("class"))
        source_type = normalize_threat_type(origin.get("threatType"))

        feed_names: dict[str, str] = {}
        declarations: dict[str, dict] = {}
        declared_feeds = origin.get("feeds")
        if isinstance(declared_feeds, dict):
            for event_id, spec in declared_feeds.items():
                if isinstance(spec, str):
                    spec = {"name": spec}
                if not isinstance(spec, dict):
                    continue
                name = str(spec.get("name") or "").strip()
                if not name:
                    continue
                feed_names[str(event_id)] = name
                declarations[name] = {
                    "class": normalize_declared_class(spec.get("class") or source_class),
                    "threatType": normalize_threat_type(
                        spec.get("threatType") or source_type
                    ),
                }

        self._identity_cache = {
            "instance": instance,
            "sourceUrl": str(origin.get("sourceUrl") or self.misp_url),
            "feed": str(origin.get("feed")).strip() if origin.get("feed") else None,
            "class": source_class,
            "threatType": source_type,
            "feedNames": feed_names,
            "declarations": declarations,
        }
        return self._identity_cache

    def _build_origin(self, attribute: dict, event: object, origin_url: str | None) -> dict:
        # Some restSearch responses put all event context inside the attribute.
        # Keep a sibling Event authoritative when both layouts are present.
        if not isinstance(event, dict) or not event:
            nested_event = attribute.get("Event")
            event = nested_event if isinstance(nested_event, dict) else {}
        event_id = attribute.get("event_id")
        if not event.get("id") and type(event_id) in (str, int) and event_id:
            event = {**event, "id": event_id}
        identity = self._identity()
        feed = identity["feed"] or event_feed(event, identity["feedNames"])
        declaration = identity["declarations"].get(feed, {})

        return {
            "sourceType": "misp",
            "sourceId": f"{identity['instance']}/{feed}",
            "sourceUrl": identity["sourceUrl"],
            "originUrl": origin_url,
            "externalId": str(attribute.get("uuid") or ""),
            # The declaration of the feed, stored as it was made; the record's tags and
            # comment are kept beside it as evidence, not resolved into a type here.
            "declaredClass": declaration.get("class", identity["class"]),
            "declaredThreatType": declaration.get("threatType", identity["threatType"]),
            "context": _context(attribute, event) or None,
        }


def _domain_from_attribute(attribute: dict) -> tuple[str | None, str | None]:
    """Domain carried by an attribute and, for URL attributes, the URL itself."""
    attr_type = str(attribute.get("type") or "").strip().lower()
    value = str(attribute.get("value") or "").strip()
    if not value:
        return None, None
    if attr_type == "domain":
        return value, None
    if attr_type == "url":
        return host_from_url(value), value
    return None, None


def _context(attribute: dict, event: object) -> dict:
    """Event/attribute context of one record, including the tags the source attached.

    The tags ride inside the context because the Connect JDBC source can read neither a
    ``text[]`` nor a ``jsonb`` column: the registry keeps one JSONB evidence blob and the
    connector flattens the fields it needs into text columns.
    """
    event = event if isinstance(event, dict) else {}
    org = event.get("Orgc") or event.get("Org") or {}
    context = {
        "eventId": event.get("id"),
        "eventUuid": event.get("uuid"),
        "eventInfo": event.get("info"),
        "eventOrg": org.get("name") if isinstance(org, dict) else org,
        "eventDate": event.get("date"),
        "category": attribute.get("category"),
        "attributeType": attribute.get("type"),
        "toIds": attribute.get("to_ids"),
        "sourceFirstSeen": attribute.get("first_seen"),
        "sourceLastSeen": attribute.get("last_seen"),
        "comment": attribute.get("comment"),
        "tags": normalize_tags(attribute.get("Tag")),
    }
    return {key: value for key, value in context.items() if value not in (None, "", [])}


def _attribute_records(payload: object):
    """Normalize every ``attributes/restSearch`` response shape into attribute records.

    Depending on the PyMISP version and on ``includeContext``, the body is
    ``{"Attribute": [...]}``, ``{"response": {"Attribute": [...]}}`` or
    ``{"response": [{"Attribute": {...}, "Event": {...}}]}``.
    """
    if isinstance(payload, dict) and len(payload) == 1 and "response" in payload:
        payload = payload["response"]
    if isinstance(payload, dict) and "errors" in payload:
        # PyMISP returns JSON 4xx responses as errors instead of raising.
        # Let the caller's backoff preserve the window rather than treating the
        # error as a short successful page. Do not copy the response body.
        errors = payload["errors"]
        status = errors[0] if isinstance(errors, (list, tuple)) and errors else None
        detail = f" (HTTP {status})" if type(status) is int and 400 <= status < 600 else ""
        raise RuntimeError(f"MISP attribute search failed{detail}")
    records = payload if isinstance(payload, list) else [payload]

    for record in records:
        if not isinstance(record, dict):
            continue
        attribute = record.get("Attribute", record)
        event = record.get("Event")
        if isinstance(attribute, list):
            for item in attribute:
                yield {"Attribute": item, "Event": event}
        elif isinstance(attribute, dict):
            yield {"Attribute": attribute, "Event": event}
