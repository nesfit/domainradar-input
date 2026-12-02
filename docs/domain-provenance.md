# Domain provenance in the loader

Every domain carries where it came from: the loader writes one row per *domain x source x
record of that source* into the `domain_origin` table (see `thor-infra-ansible`), and a
separate Kafka Connect pipeline carries it to MongoDB. The collector pipeline
(`domains_input` -> `to_process_zone` -> collectors -> `raw_*`) is not touched.

The loader stores **facts and declarations, not labels**. Which declaration wins over a
record's tags, and how a declared threat type maps to the dataset's tag vocabulary, is
computed in `thor-dataset-thing` where that mapping is versioned - so changing the mapping
never means collecting the data again.

## Declaring the source

A source block can carry an optional `origin` object next to `type`/`args`/`kwargs`. The
generic form declares the whole source; a MISP source additionally declares its feeds:

```json
{
  "type": "MISPSource",
  "args": [],
  "kwargs": { "misp_url": "https://misp.example/", "misp_key": "...", "misp_feed_eventids": [] },
  "origin": {
    "sourceType": "misp",
    "sourceId": "misp:liberouter-thor",
    "sourceUrl": "https://misp.example/",
    "class": "malicious",
    "feeds": {
      "1": { "name": "phishtank",          "threatType": "phishing" },
      "3": { "name": "openphish",          "threatType": "phishing" },
      "6": { "name": "cybercrime-tracker", "threatType": "botnet_cnc" }
    }
  }
}
```

- `sourceType` is one of `misp`, `file`, `elk`, `manual` (`unknown` when the block has none).
- `sourceId` is the declared, stable identity of the source; without it the record is
  dropped, because a row that cannot name its source is indistinguishable from any other.
  For MISP the per-record identity is `<sourceId>/<feed>`.
- `class` is the declared class of everything the source yields: `malicious`, `benign` or
  `unlabeled` (the default). It is what tells a domain that arrived from a malicious feed
  apart from one seen in benign traffic; it is a declaration, never inferred from data.
- `threatType` is an optional source-level default, validated as a lowercase slug. The
  loader stores it verbatim and does not map or rank it.
- `feeds` (MISP only) maps a MISP event id to a feed declaration: `name` is the feed
  identity used in `sourceId`, and `class`/`threatType` override the source defaults for
  that feed. MISP does not expose "which feed" on an event, so this map has to be declared;
  ThreatFox daily events are recognized by owner (`abuse.ch`) and title instead, without
  configuration (they then get the source-level defaults).
- `feed` pins a single-feed source, so no event map is needed.

A source without an `origin` block keeps working unchanged - its domains are collected,
they just have no provenance. The `origin` key is also accepted when a configuration
arrives through `configuration_change_requests`.

## What is recorded

| field | meaning |
|---|---|
| `sourceType` | `misp` / `file` / `elk` / `manual` / `unknown` |
| `sourceId` | `<instance>/<feed>`, e.g. `misp:liberouter-thor/openphish` |
| `sourceUrl` | URL of the source instance |
| `originUrl` | the indicator URL itself (only for `url` attributes) |
| `externalId` | identity of the record in the source (MISP attribute uuid) |
| `declaredClass` | `malicious` / `benign` / `unlabeled` - the feed/source declaration |
| `declaredThreatType` | the declaration as written (lowercase slug), or null |
| `context` | `eventId`, `eventUuid`, `eventInfo`, `eventOrg`, `eventDate`, `category`, `attributeType`, `toIds`, `sourceFirstSeen`, `sourceLastSeen`, `comment`, `tags` (the tag names the source attached to this record) |

The tags live in `context` because the Connect JDBC source drops `jsonb` and array columns
from a record; the connector projects them as text, so Mongo carries the tag list as the
JSON text of the array.

Recommended values for a declared threat type are the authority producer's normalized
sublabels (`phishing`, `malware`, `botnet_cnc`, `payload_delivery`, `spam`,
`compromised_website`, ...). Family names and any finer mapping belong to the dataset build,
not to the collector.

## Domains that never reach the pipeline

Domains dropped by a filter are not stored at all. STORE domains (Cloudflare top lists) are
written to `domains_input` and to `domain_origin` with `sent_to_pipeline = false`, so they
stay in Postgres but are never sent to Kafka or Mongo.

## Canonicalization

Domain names are canonicalized before they reach the filters and the outputs (lowercase,
no scheme/userinfo/port/path, no trailing dot, IDNA -> punycode) - the same rules the
dataset tool joins on (`thordata.domain_keys.canonical_domain`), so the registry keys match
the collector documents.

MISP polling only advances the cursor after a complete response window. A full
final page at the bounded page limit is reported as an error; the cursor is
retained and the source backs off. Repeated cap errors require resolving the
backlog explicitly, not guessing that the unreturned records were delivered.
