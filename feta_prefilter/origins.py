"""Domain provenance records -- where a domain was seen, what its source declares
about it, and the raw evidence the source attached to the record.

The loader stores facts and declarations; it does not resolve them into a label.
Which declaration wins over a record's tags, and how a declared threat type maps
to the dataset's tag vocabulary, is computed in ``thordata`` where that mapping is
versioned. Keeping the resolution out of the collector means a changed mapping
never needs the data to be collected again.
"""

from __future__ import annotations

import re

# Where the record came from. ``unknown`` covers sources that were not given an origin
# block yet; it is a real value, not an empty one, so a query can find them.
SOURCE_TYPES = ("misp", "file", "elk", "manual", "domainradar", "unknown")

# Declared class of everything a feed/source yields. It is a property of the source,
# not of the domain, and it is what the label layer needs to tell a domain that came
# from a malicious feed apart from one seen in benign traffic.
DECLARED_CLASSES = ("malicious", "benign", "unlabeled")
DEFAULT_DECLARED_CLASS = "unlabeled"

# A declared threat type is an operator statement, so it is validated as a lowercase
# slug and stored verbatim (``malware:remcos`` is allowed -- the family is the operator's
# own statement). Recommended values are the authority producer's normalized sublabels
# (phishing, malware, botnet_cnc, payload_delivery, spam, ...); the loader deliberately
# does not map or rank them -- thordata owns the vocabulary and its version.
_THREAT_TYPE_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}(?::[a-z0-9._-]{1,32})?$")

MAX_TAGS = 50


def normalize_threat_type(value: object) -> str | None:
    """Validate a declared threat type; ``None`` when it is not a lowercase slug."""
    if value is None:
        return None
    s = str(value).strip().lower()
    return s if _THREAT_TYPE_RE.match(s) else None


def normalize_declared_class(value: object) -> str:
    """One of ``malicious`` / ``benign`` / ``unlabeled`` (the default)."""
    s = str(value).strip().lower() if value is not None else ""
    return s if s in DECLARED_CLASSES else DEFAULT_DECLARED_CLASS


def normalize_tags(value: object) -> list[str]:
    """Tag names of one record, deduplicated and bounded (they are evidence, not labels)."""
    names: list[str] = []
    seen: set[str] = set()
    items = value if isinstance(value, (list, tuple, set)) else []
    for tag in items:
        name = tag.get("name") if isinstance(tag, dict) else tag
        name = str(name).strip() if name else ""
        key = name.lower()
        if not name or key in seen:
            continue
        seen.add(key)
        names.append(name)
        if len(names) >= MAX_TAGS:
            break
    return names


def normalize_origin(raw: object) -> dict | None:
    """Validate and normalize one origin record.

    Returns ``None`` when the record cannot identify a source, because a row without an
    identity would be indistinguishable from every other unknown source.
    """
    if not isinstance(raw, dict):
        return None

    source_id = str(raw.get("sourceId") or "").strip()
    if not source_id:
        return None

    source_type = str(raw.get("sourceType") or "").strip().lower()
    if source_type not in SOURCE_TYPES:
        source_type = "unknown"

    context = raw.get("context")
    if not isinstance(context, dict):
        context = None

    return {
        "sourceType": source_type,
        "sourceId": source_id,
        "sourceUrl": _clean(raw.get("sourceUrl")),
        "originUrl": _clean(raw.get("originUrl")),
        "externalId": _clean(raw.get("externalId")) or "",
        "declaredClass": normalize_declared_class(
            raw.get("declaredClass") or raw.get("class")
        ),
        "declaredThreatType": normalize_threat_type(
            raw.get("declaredThreatType") or raw.get("threatType")
        ),
        "context": context,
    }


def origin_key(origin: dict) -> tuple[str, str]:
    """Identity of an origin record -- the same key the registry is unique on."""
    return origin["sourceId"], origin["externalId"]


def event_feed(event: object, feed_names: dict[str, str]) -> str:
    """Feed name for a MISP event, from the declared map or a derived rule.

    MISP does not expose "which feed" on an event; the mapping lives in ``feeds/index``
    and has to be declared. ThreatFox publishes daily events instead of one fixed event,
    so it is recognized by its owner and event title.
    """
    event = event if isinstance(event, dict) else {}
    event_id = str(event.get("id") or "")
    if event_id and event_id in feed_names:
        return feed_names[event_id]

    org = event.get("Orgc") or event.get("Org") or {}
    org_name = str(org.get("name") if isinstance(org, dict) else org).strip().lower()
    info = str(event.get("info") or "").strip().lower()
    if org_name == "abuse.ch" and info.startswith("threatfox"):
        return "threatfox"
    return "unknown"


def _clean(value: object) -> str | None:
    if value is None:
        return None
    s = str(value).strip()
    return s or None
