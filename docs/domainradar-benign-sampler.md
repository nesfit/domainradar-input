# CESNET DomainRadar benign sampler

This optional loader source does not replace or reconfigure MISP. It makes read-only,
bounded indexed ID probes against `public.domain` and joins `public.domains_input`
to use its actual sighting timestamp. It excludes missing/negative aggregate scores
and uses a strict upper cutoff. Sparse IDs or few eligible rows may underfill a batch;
it does not scan the whole table or increase its budget.

Keep the password in the loader-only 0600 libpq passfile. The environment value
contains the password-free DSN; do not put DSNs or credentials in Kafka dynamic config:

```text
THOR_DOMAINRADAR_DSN="host=var.liberouter.org port=13110 dbname=domainradar user=thor_benign_sampler sslmode=disable connect_timeout=3 passfile=/run/secrets/domainradar-sampler-pgpass"
```

TLS is verified by default; `disable` is explicit for the approved relay. The
sampler passes the file parameter to libpq, which matches the exact host/port/db/user.
From the loader network run the standalone, counts-only probe first:

```sh
python3 -m feta_prefilter.domainradar_sampler_probe --batch-size 10 --probe-limit 512
```

For the dynamic source, keep the existing sources, filters and outputs intact.
The new source is dry by default and has independent polling/error backoff:

```json
{"type":"DomainRadarBenignSource","args":[],"kwargs":{"dry_run":true,"max_probability":0.2,"lookback_hours":24,"batch_size":10,"probe_limit":512,"poll_interval_s":900}}
```

Only after an approved pilot set `dry_run` to false. Successful samples are then
emitted to existing filters with stable source `domainradar:cesnet`, row ID and
declared class `benign`. The latter is not a TI label. The source sighting and
analysis timestamps are separate. A failed sampler read emits nothing and backs off;
other sources continue after its bounded database attempt.
