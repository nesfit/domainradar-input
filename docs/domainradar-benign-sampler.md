# CESNET DomainRadar benign sampler

Optional loader source with no automatic historical backfill. It polls by
`domains_input.last_seen`, uses the latest stored score regardless of score age,
and accepts only `0 <= score < max_probability`. Scores are not TI labels.
MISP is unchanged.

## Before enabling

DR currently needs an operator-reviewed index. This example is **not** run by
the loader or any THOR deployment task:

```sql
CREATE INDEX CONCURRENTLY domains_input_thor_last_seen_domain_idx
    ON public.domains_input (last_seen, domain);
```

Check its validity and verify an indexed plan and window volume with bounded,
read-only probes before activating. The source checks the actual index on each
connection and refuses to scan if it is missing. This also preserves the existing
narrow input-table grants: the keyset uses the already granted unique domain
column, not the previously ungranted input row ID. No DB write privilege is needed.

Mount the persistent checkpoint directory separately from the loader-only 0600
libpq passfile. The environment value contains the password-free DSN; do not
put DSNs or credentials in Kafka dynamic config:

```text
THOR_DOMAINRADAR_DSN="host=pg-relay.example.org port=13110 dbname=domainradar user=thor_benign_sampler sslmode=disable connect_timeout=3 passfile=/run/secrets/domainradar-sampler-pgpass"
```

TLS is verified by default; `disable` is explicit for the approved relay.
Validate one read-only page and note that its output is **not** a total window count:

```sh
python3 -m feta_prefilter.domainradar_sampler_probe --window-minutes 15 --batch-size 10 --page-size 128
```

## Pilot and normal operation

Keep the existing sources, filters and outputs intact. Use at most one active
instance with exclusive use of its dedicated state path. Prepare the writable
mount for the verified effective loader UID. Omit the source or keep it in dry
mode until the operator explicitly approves the pilot:

```json
{"type":"DomainRadarBenignSource","args":[],"kwargs":{"dry_run":true,"state_path":"/var/lib/thor/domainradar-sampler/state.json","initial_lookback_minutes":0,"max_probability":0.2,"window_minutes":15,"batch_size":10,"page_size":128,"poll_interval_s":900}}
```

With `dry_run: false`, the first run with no state starts from now by default.
An operator may explicitly set an initial lookback (minutes, max seven days)
for a new state file; it does not rewind any existing checkpoint. Every poll
offers at most one page and at most ten candidates by default, not an entire
window at once. There is no catch-up burst. The index supplies at most 129 rows
by default, then a bounded unique-key join obtains the historical scores.
Gapped analysis IDs play no part in selection.

A window is start-inclusive, end-exclusive. A partial page resumes at
`(last_seen, domain)`, which handles equal timestamps without requiring a
new column grant. The checkpoint changes only after the loader's synchronous
PostgreSQL input/provenance handoff, or after an empty/fully filtered page is
processed with that output configured. Failed writes replay rather than
advancing the checkpoint. This is not a Kafka/collector delivery guarantee.
Intentional filter drops count as handled. Other sources still run when reading
DR fails; an individual read is bounded and the source backs off.

A small cap can accumulate backlog; monitor the logged lag and choose a rate
the collector can actually drain before moving beyond the pilot. Do not solve
lag by deleting state or silently dropping unfinished pages. DR stores the
latest sighting, not an append-only event stream. Rows whose timestamp moves to
a later window can be handled there. Late-scored rows that never get another
sighting still need a later, separately approved reconciliation policy.
