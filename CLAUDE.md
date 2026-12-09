# CLAUDE.md

This file guides Claude Code when working in this repository.

## Project overview

`dynamic-dns-route53` is a small Python application that keeps DNS records for **one domain** in
**AWS Route53** up to date. Address records (`A`/`AAAA`) always point at the **current public IP
address** (dynamic DNS); hostname records (`CNAME`, `MX`, `NS`, `SRV`) point at hostnames declared in
the config file. It runs in a container and is deployed to Kubernetes via a **Helm chart** as a
**CronJob**: each run is a short-lived, one-shot execution that checks the current state and exits.

### What a single run does

A run has two strictly separated phases. **Nothing is written to Route53 until every check in phase 1
has passed.**

**Phase 1 – validate and plan (read-only):**

1. Load settings from environment variables and validate them.
2. Load the config file (`DDNS_CONFIG_FILE`) and validate it completely (schema, per-record and
   cross-record rules, see [Record validation](#record-validation)).
3. Determine the current public IP address(es) – IPv4 only if any `A` record is configured, IPv6 only
   if any `AAAA` record is configured – and validate them (`ipaddress` module, correct family,
   public/global address). Skipped entirely when the config contains only hostname records.
4. Fetch the hosted zone via `GetHostedZone` using the `hostedZoneId` from the config file (required,
   no lookup by name) and verify:
   - the zone exists and is a **public** zone (private zones have no reachable nameservers),
   - the zone name equals `domain` (guards against a wrong `hostedZoneId`),
   - the zone has a delegation set; take its authoritative nameservers from it.
5. **Check via DNS:** for each configured record, issue a DNS query for `(name, type)` directly
   against the zone's authoritative Route53 nameservers (not a caching resolver, so the answer is never
   stale) and compare the answer – values and TTL – with the desired state: the current public IP for
   `A`/`AAAA`, the configured hostname values for `CNAME`/`MX`/`NS`/`SRV`, and the configured TTL.
6. For every record with a mismatch (record missing / `NXDOMAIN` / `NODATA`, different values, or
   different TTL), check for **conflicts** in the zone that Route53 would reject (see
   [Conflicts](#conflicts-with-existing-records)). Any conflict fails the run.
7. Build the change plan: one `UPSERT` per mismatched record with exactly the desired values.

**Phase 2 – apply:**

8. If the plan is empty, do nothing – no Route53 write API call is made. With `DDNS_DRY_RUN=true`,
   log the plan and stop here.
9. Otherwise submit all changes as **one** `ChangeResourceRecordSets` batch (Route53 applies a batch
   atomically: all or nothing) and wait for it to reach `INSYNC` (`GetChange`) within
   `DDNS_CHANGE_TIMEOUT`.
10. Log what happened and exit with `0`.

The run must be **idempotent**: running it repeatedly with an unchanged public IP and config makes no
changes in Route53.

### Error handling

Errors are monitored on the Kubernetes platform (failed Jobs trigger alerts), so the application must
**always fail loudly** – never skip, degrade or partially succeed:

- Any error in any step logs a clear message (what failed, for which record, why) and exits non-zero.
  There is no "best effort" mode: e.g. if the IPv6 lookup fails, the `A` records are not updated either.
- Because phase 1 runs completely before phase 2 and the batch is atomic, a failed run leaves Route53
  unchanged – except when the timeout in step 9 is hit after submitting (the change may still be
  applied by Route53; log the change id).
- Errors include, among others: invalid settings or config file, IP lookup failure / invalid IP,
  hosted zone not found / private / name mismatch, DNS query failures, conflicts, AWS API errors,
  and `INSYNC` timeout.
- DNS query failures other than `NXDOMAIN`/`NODATA` (timeouts, `SERVFAIL`, `REFUSED`) are errors:
  retry against the other authoritative nameservers, and if all fail, fail the run – never treat an
  unreachable nameserver as "record missing".
- The IP lookup may retry a few times (bounded, short backoff) within `DDNS_HTTP_TIMEOUT`; after that
  it fails the run.
- Don't catch exceptions to continue; catch only to add context and re-raise. The entrypoint is the
  single place that logs the final error and sets the exit code.

## DNS record management via GitOps

The records to manage are declared in the Helm values file, which lives in a GitOps repository and is
deployed by Argo CD or Flux:

```
GitOps repo (values.yaml)  ──Argo CD / Flux──▶  ConfigMap (records.yaml)  ──mounted──▶  CronJob pod
```

- Changing DNS means editing `values.yaml` and opening a pull request. After the merge, the GitOps tool
  syncs the ConfigMap and the next CronJob run applies the change. No manual `kubectl`/`helm` calls.
- Invalid values must be caught as early as possible, in this order: Helm (`values.schema.json` +
  template checks) during `helm lint`/`helm template` in the GitOps repo's CI and in Argo CD/Flux,
  then the application's `--validate-only` mode in CI, and finally the full validation at runtime.
- Git stores record **names, types and TTLs**, plus the hostname values of `CNAME`/`MX`/`NS`/`SRV`
  records. IP addresses are never stored in git; the application determines the IP at runtime.
- No secrets in git: AWS access comes from IRSA / pod identity or an `aws.existingSecret` reference
  to a Secret created outside the chart. The chart never renders credentials itself.

### Values format

```yaml
# values.yaml (in the GitOps repo)
schedule: "*/5 * * * *"

dns:
  domain: example.com
  hostedZoneId: Z0123456789ABC   # required
  defaultTtl: 300
  records:
    - name: example.com          # apex
      type: A
    - name: home.example.com
      type: A
      ttl: 60                    # optional, overrides defaultTtl
    - name: vpn.example.com
      type: AAAA                 # IPv6
    - name: "*.home.example.com" # wildcard
      type: A
    - name: www.example.com
      type: CNAME
      values: ["home.example.com"]   # exactly one target
    - name: example.com
      type: MX
      values:
        - { preference: 10, host: mx1.example.net }
        - { preference: 20, host: mx2.example.net }
    - name: lab.example.com          # delegate a subdomain
      type: NS
      values: ["ns1.lab-dns.example.net", "ns2.lab-dns.example.net"]
    - name: _sip._tcp.example.com
      type: SRV
      values:
        - { priority: 10, weight: 60, port: 5060, target: home.example.com }
```

The chart renders the `dns` block unchanged into a ConfigMap key `records.yaml`, mounted read-only at
`/config/records.yaml`. The root of `records.yaml` (and of `examples/records.yaml`) is the
**content** of the `dns:` block, i.e. `domain`, `hostedZoneId`, … at the top level, without a `dns:` key:

```yaml
# templates/configmap.yaml
apiVersion: v1
kind: ConfigMap
metadata:
  name: {{ include "ddns.fullname" . }}
data:
  records.yaml: |
    {{- toYaml .Values.dns | nindent 4 }}
```

The CronJob pod template carries a `checksum/config` annotation (sha256 of the rendered ConfigMap) so
config changes produce a visible diff in the GitOps tool.

### Config file schema (pydantic models in `models.py`)

- `DnsConfig`: `domain: str` (required), `hostedZoneId: str` (**required**), `defaultTtl: int = 300`
  (60–86400), `records: list[RecordConfig]` (at least one).
- `RecordConfig`: a pydantic **discriminated union on `type`**. Every variant has `name: str`
  (required) and `ttl: int | None` (falls back to `defaultTtl`, same range); `type` is required for
  all records.
  - `AddressRecord` – `type: Literal["A", "AAAA"]`, **no** `values` field (value is always the current
    public IP).
  - `CnameRecord` – `type: Literal["CNAME"]`, `values: list[str]` with exactly one hostname.
  - `NsRecord` – `type: Literal["NS"]`, `values: list[str]` (≥ 1 hostname).
  - `MxRecord` – `type: Literal["MX"]`, `values: list[MxValue]` (≥ 1), `MxValue`:
    `preference: int` (0–65535), `host: str`.
  - `SrvRecord` – `type: Literal["SRV"]`, `values: list[SrvValue]` (≥ 1), `SrvValue`:
    `priority`, `weight`, `port` (each `int`, 0–65535), `target: str`.
- The models convert to/from the Route53 `ResourceRecords[].Value` presentation format
  (e.g. `10 mx1.example.net.`, `10 60 5060 home.example.com.`); the YAML stays structured.

### Supported record types

| Type    | Value                          | Source                        |
|---------|--------------------------------|-------------------------------|
| `A`     | IPv4 address                   | current public IPv4 (runtime) |
| `AAAA`  | IPv6 address                   | current public IPv6 (runtime) |
| `CNAME` | one hostname                   | config file                   |
| `MX`    | preference + mail host         | config file                   |
| `NS`    | nameserver hostnames           | config file                   |
| `SRV`   | priority, weight, port, target | config file                   |

All other Route53 types are rejected by validation because they fit neither model (a dynamic IP or a
simple hostname value):

- `PTR`: belongs in reverse (`in-addr.arpa` / `ip6.arpa`) zones, not in the forward domain managed here.
- `NAPTR`, `HTTPS`, `SVCB`: hostname plus complex regexp / service-parameter syntax.
- `TXT`, `SPF`, `CAA`: free-text / policy values.
- `DS`, `SSHFP`, `TLSA`: key and certificate fingerprints.
- `SOA`: managed by Route53 itself.

Alias records, routing policies (weighted, latency, failover, geo, …) and health checks are out of
scope as well. Records of other types for the same names (e.g. a manually managed `TXT` or `CAA`) are left
untouched.

### Record validation

Records must be fully validated before any DNS query or AWS call; a single invalid record fails the
whole run (nothing is applied). Collect **all** validation errors and report them together (pydantic
does this by default), each naming the offending record (`name`/`type`) and the reason.

General rules:
- `domain` must be a valid DNS name (normalised like record names); `hostedZoneId` must look like a
  Route53 zone id (`Z` + uppercase alphanumerics; strip an optional `/hostedzone/` prefix).
- TTL (`defaultTtl` and per-record `ttl`) within 60–86400.
- Accept the camelCase keys used in `values.yaml` (pydantic aliases); unknown keys (e.g. `values` on
  an `A` record, or a typo inside an MX/SRV value) are an error (`extra="forbid"` on every model) so
  typos in the GitOps repo fail fast.
- `type` must be one of `A`, `AAAA`, `CNAME`, `MX`, `NS`, `SRV`; any other value (including valid
  Route53 types like `TXT` or `PTR`) is rejected with a message listing the supported types.
- Every record name must equal `domain` or be a subdomain of it (a single leading `*.` wildcard label
  is allowed) – reject anything else.
- Names must be valid DNS names: labels 1–63 chars, total ≤ 253 chars, letters/digits/hyphens/
  underscores, no leading/trailing hyphen. Underscores are needed for common names like ACM
  validation (`_abc123.example.com`), DKIM (`s1._domainkey.example.com`), `_acme-challenge` and SRV
  owner names.
- Normalise names and hostname values: lowercase, strip trailing dot (add it back only when talking
  to Route53/DNS).
- No duplicate `(name, type)` pairs (checked after normalisation); no duplicate values within a record.

Hostname values (`CNAME`/`NS` values, MX `host`, SRV `target`):
- May be outside `domain`; no `*` wildcard labels.
- `CNAME` targets: same rules as names (underscores allowed, e.g. `_xyz.acm-validations.aws`).
- `NS` values, MX `host`, SRV `target`: strict hostnames – letters/digits/hyphens only, no underscores.
- Must not be IP address literals (reject anything `ipaddress` parses).

Per-type rules:
- `A`/`AAAA`: a `values` field is an error.
- `CNAME`: exactly one value; not allowed at the zone apex (`name == domain`); no other record of any
  type in the config may have the same name; the target must not equal the record's own name.
- `NS`: not allowed at the zone apex (Route53 manages the apex NS set); no other record in the config
  may exist at or below a delegated name (it would be hidden by the delegation).
- `MX`: `preference` 0–65535.
- `SRV`: owner name must start with `_<service>._<proto>.` (proto `tcp`, `udp` or `tls`);
  `priority`/`weight`/`port` 0–65535.
- `MX` hosts and `SRV` targets must not point at a name configured as `CNAME` in the same file
  (RFC 2181 §10.3).

The Helm chart enforces as much of this as possible before anything is deployed (see
[Helm chart](#helm-chart)); the application always re-validates everything itself, since the config
file is its only source of truth.

### Comparing DNS answers with the desired state

- `A`/`AAAA`: the desired state is exactly one IP (current public IPv4 / IPv6); an answer with more
  than one IP is a mismatch. Compare IPs as `ipaddress` objects (not strings), so differing IPv6
  notations are equal.
- `CNAME`/`MX`/`NS`/`SRV`: compare the answer's rdata with the configured values as **sets** (order
  does not matter), with hostnames normalised (lowercase, absolute) on both sides.
- Query the configured type itself (e.g. `CNAME` for a CNAME record).
- Only use RRsets from the answer section whose owner name **and** type exactly match the query. A
  query for `A` at a name holding a `CNAME` returns the CNAME plus the target's IPs – those IPs must
  not be counted as the record's value (the record is "missing"; the conflict check then fails the run).
- The response must be authoritative (`AA` flag set). A non-authoritative answer – e.g. a referral
  because the name lies below a subdomain delegated manually in Route53 – fails the run.
- Exception for `NS` records below the apex: Route53 answers with a referral (no `AA`); read the
  delegation from the authority section of that referral.
- TTL counts as a mismatch too; authoritative answers return the configured TTL, so compare exactly.
- A wildcard record is checked by querying the literal `*.` name.

### Conflicts with existing records

Before planning an `UPSERT`, read the existing record sets at that name via `ListResourceRecordSets`
(`StartRecordName=<name>`, stop at the first different name) and fail the run with a clear error if
Route53 would reject the change.

Names returned by the API are absolute (trailing dot) and escape special characters as octal
(`*` → `\052`, other non-alphanumerics likewise); decode and normalise them before comparing, otherwise
wildcard records never match. Route53 sorts by reversed labels, so iterate until the name differs –
don't rely on `MaxItems=1`.

Conflicts:

- A `CNAME` is configured, but the name holds records of any other type in the zone (e.g. a manually
  created `A` or `TXT`).
- A non-`CNAME` type is configured, but the name holds a `CNAME` in the zone.
- The name holds an alias record or a record set with a routing policy (`SetIdentifier`) of the same
  type – the app only manages simple records.

This also covers **changing a record's type** in git (e.g. `A` → `CNAME`): since the app never deletes,
the run fails until the old record is deleted manually in Route53.

### Ownership / deletion

The application **only creates and updates** the records listed in the config file. A configured
`(name, type)` record set is fully owned by the config: existing values and TTL in Route53 are
**overwritten** without asking, including values that were changed manually.

It never deletes records and never touches other `(name, type)` record sets in the hosted zone (e.g.
manually managed TXT records). Removing an entry from `values.yaml` therefore leaves the record in
Route53; delete it manually if needed.

Possible later extension (not implemented, don't add unless asked): write a TXT ownership marker next
to each managed record (external-dns style) and delete only records carrying that marker.

## Tech stack

- Python 3.15
- [uv](https://docs.astral.sh/uv/) for dependency management (`pyproject.toml` + `uv.lock`)
- `boto3` for Route53 access
- `dnspython` for DNS queries against the authoritative nameservers
- `pydantic` for the config file schema, `pydantic-settings` for environment variables, `PyYAML` to read the file
- `pytest` + `moto` for tests (mock AWS, never hit real Route53 in tests); DNS queries are stubbed
- `ruff` for linting and formatting, `ty` for type checking
- Podman for building and running container images (multi-stage build, slim base image, runs as non-root)
- Helm 3 chart deploying a Kubernetes `CronJob`

## Repository layout (target)

```
.
├── src/dynamic_dns_route53/
│   ├── __init__.py
│   ├── __main__.py        # entrypoint: python -m dynamic_dns_route53
│   ├── settings.py        # runtime settings from env vars (pydantic-settings)
│   ├── models.py          # pydantic models + record validation
│   ├── config.py          # load + validate the YAML config file
│   ├── ip_lookup.py       # determine current public IP
│   ├── dns_check.py       # query authoritative nameservers, compare answers
│   └── route53.py         # get hosted zone nameservers, upsert records in Route53
├── tests/
│   └── helm/
│       ├── valid/         # values files that must render
│       └── invalid/       # values files that must fail (one rule violation each)
├── examples/
│   ├── records.yaml       # sample config file for local runs
│   └── values.yaml        # sample Helm values incl. a full dns block
├── Containerfile          # built with podman
├── pyproject.toml
├── uv.lock
└── helm/dynamic-dns-route53/
    ├── Chart.yaml
    ├── values.yaml
    ├── values.schema.json   # JSON Schema validation of values
    ├── ci/                  # ONLY valid values files (chart-testing renders each one)
    └── templates/
        ├── _helpers.tpl     # incl. "ddns.validate" (cross-field checks with fail)
        ├── configmap.yaml   # renders .Values.dns into records.yaml, includes ddns.validate
        ├── cronjob.yaml     # mounts the ConfigMap at /config
        └── serviceaccount.yaml
```

## Runtime settings (environment variables)

Runtime behaviour is configured via environment variables (prefix `DDNS_`), set by the Helm chart.
The DNS records themselves are **not** env vars – they come from the config file. Settings are
validated too (URLs must be `https`, timeouts > 0, log level one of the standard names); invalid
settings fail the run before anything else happens.

| Variable                 | Description                                              | Default |
|--------------------------|----------------------------------------------------------|---------|
| `DDNS_CONFIG_FILE`       | Path to the records config file                          | `/config/records.yaml` |
| `DDNS_IPV4_LOOKUP_URL`   | Service returning the public IPv4 as plain text          | `https://checkip.amazonaws.com` |
| `DDNS_IPV6_LOOKUP_URL`   | Service returning the public IPv6 as plain text          | `https://api6.ipify.org` |
| `DDNS_DNS_TIMEOUT`       | Timeout in seconds per DNS query                         | `5` |
| `DDNS_HTTP_TIMEOUT`      | Total timeout in seconds for the public IP lookup        | `10` |
| `DDNS_CHANGE_TIMEOUT`    | Max seconds to wait for the change to reach `INSYNC`     | `120` |
| `DDNS_DRY_RUN`           | Log intended changes without applying them               | `false` |
| `DDNS_LOG_LEVEL`         | Log level                                                | `INFO`  |

AWS credentials and region use the standard boto3 chain (`AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`,
`AWS_REGION`, or IRSA / pod identity via the service account). Never hard-code credentials, and never
log secrets.

Minimal IAM permissions required (scoped to the single hosted zone ARN where possible):
`route53:GetHostedZone`, `route53:ListResourceRecordSets` (conflict check),
`route53:ChangeResourceRecordSets`, and `route53:GetChange`.

### Validate-only mode

`python -m dynamic_dns_route53 --validate-only` loads and validates settings and the config file
(phase 1, steps 1–2) and exits – no network access, no AWS credentials needed. Intended for the GitOps
repo's CI, e.g. against the `dns` block extracted from `values.yaml`:

```bash
yq '.dns' values.yaml > /tmp/records.yaml
podman run --rm -v /tmp/records.yaml:/config/records.yaml:ro dynamic-dns-route53:dev --validate-only
```

The entrypoint accepts this single command-line flag (parsed with `argparse`); all other behaviour is
configured via environment variables.

### Network requirements

The pod needs outbound access to:
- DNS (UDP **and** TCP port 53) to the Route53 nameservers, and to the cluster DNS to resolve the
  nameservers' own hostnames (`ns-*.awsdns-*`),
- HTTPS to the IP lookup services and the Route53 / STS API endpoints.

Document this in the chart README for clusters with an egress `NetworkPolicy`.

## Logging

Logs go to **stdout** as **JSON lines** (one JSON object per line, nothing else on stdout) and are
collected into **VictoriaLogs**. Use the field names VictoriaLogs expects by default, so no
collector-side field mapping is needed:

| Field          | Content                                                                    |
|----------------|----------------------------------------------------------------------------|
| `_msg`         | human-readable message (required, never empty)                             |
| `_time`        | timestamp, RFC 3339 in UTC with milliseconds, e.g. `2026-12-09T10:15:00.123Z` |
| `level`        | `DEBUG` / `INFO` / `WARNING` / `ERROR` / `CRITICAL`                        |
| `logger`       | Python logger name                                                         |
| `event`        | stable machine-readable event key, e.g. `record_unchanged`, `record_updated`, `run_failed` |

Context fields, only when relevant: `record_name`, `record_type`, `action`
(`unchanged`/`create`/`update`/`dry_run`), `old_values`, `new_values`, `ttl`, `hosted_zone_id`,
`change_id`, `dry_run`, `duration_ms`, `error_type`, `error`, `stacktrace`.

Rules:
- Keep it **flat**: top-level scalar fields only (lists as JSON-encoded strings or comma-separated).
  VictoriaLogs indexes every field; flat names make queries like `record_name:home.example.com` simple.
- Use stable field names and `event` values – alerts and queries depend on them; treat a rename as
  a breaking change.
- Don't set `_stream` / stream fields in the app; the collector assigns them from Kubernetes metadata.
- Exceptions: `stacktrace` as a single string field (newlines escaped by JSON), never multi-line
  output. Every failed run ends with exactly one `level=ERROR`, `event=run_failed` line.
- Every run ends with one summary line (`event=run_finished` or `run_failed`) with counts per action.
- Implement with a small custom `logging.Formatter` (stdlib only, `json.dumps`), configured once in
  the entrypoint; silence boto3/botocore/urllib3 below `WARNING` unless `DDNS_LOG_LEVEL=DEBUG`.
- Never log secrets or AWS credentials.

## Common commands

```bash
uv sync                                   # install dependencies
DDNS_CONFIG_FILE=examples/records.yaml DDNS_DRY_RUN=true \
  uv run python -m dynamic_dns_route53    # run locally (needs AWS creds)
uv run pytest                             # run tests
uv run ruff check . && uv run ruff format . # lint + format
uv run ty check                           # type check

podman build -t dynamic-dns-route53:dev .
podman build --platform linux/amd64 -t dynamic-dns-route53:dev .   # cluster arch differs from host (e.g. Apple Silicon)
podman run --rm -v "$PWD/examples:/config:ro" --env-file .env dynamic-dns-route53:dev

helm lint helm/dynamic-dns-route53 -f examples/values.yaml      # default values alone fail (dns is empty)
helm template ddns helm/dynamic-dns-route53 -f examples/values.yaml

# chart validation tests: every valid file must render, every invalid file must fail
for f in tests/helm/valid/*.yaml;   do helm template t helm/dynamic-dns-route53 -f "$f" >/dev/null || echo "FAIL (should render): $f"; done
for f in tests/helm/invalid/*.yaml; do helm template t helm/dynamic-dns-route53 -f "$f" >/dev/null 2>&1 && echo "FAIL (should fail): $f"; done
```

Wrap the two loops in a script (e.g. `tests/helm/run.sh`) that exits non-zero on any unexpected result,
and run it in CI.

Deployment to clusters happens through the GitOps repo (Argo CD / Flux), not via `helm upgrade` by hand.

## Conventions

### Python
- Type hints everywhere; keep `ty` clean (`uv run ty check`).
- Keep modules small and pure where possible: config loading, IP lookup, DNS checking and Route53
  access are separate and injectable, so they can be tested independently.
- Use the standard `logging` module with the JSON format described in [Logging](#logging); log one
  line per record: unchanged / created / updated / dry-run, including old and new values on a mismatch.
- Fail loudly: every error propagates to the entrypoint, is logged, and produces a non-zero exit code
  (see [Error handling](#error-handling)).
- Validate the IP returned by the lookup service (`ipaddress` module, correct family, public/global
  address) before writing it to DNS.
- Use `yaml.safe_load` only.

### Tests
- Every behaviour change needs a test. Use `moto` to mock Route53, stub the DNS resolver and the IP lookup.
- Cover at least: DNS answer missing (`NXDOMAIN`/`NODATA`) → created, IP changed → updated,
  TTL changed → updated, multiple IPs in the answer → updated to the single current IP,
  DNS answer matches → no Route53 write call, dry-run, DNS query timeout/`SERVFAIL` on all nameservers
  → failure (no upsert), invalid IP from lookup service → failure, IPv6 lookup only when an `AAAA`
  record exists, no IP lookup at all for a hostname-only config, records of other names/types in the
  zone stay untouched, manually changed values are overwritten.
- Failure paths (each → non-zero exit and **no** `ChangeResourceRecordSets` call): IPv6 lookup fails
  while IPv4 succeeds, hosted zone not found, private zone, zone name ≠ `domain`, conflict with an
  existing record (CNAME vs. other types, alias / routing-policy record), invalid settings.
  `INSYNC` timeout → non-zero exit.
- `--validate-only`: valid config → exit 0, invalid config → non-zero, and no network/AWS calls.
- DNS answers: `A` query at a name holding a CNAME (chased target IPs in the answer) → treated as
  missing → conflict → failure; non-authoritative answer → failure; NS referral read correctly.
- Conflict check with names as Route53 returns them (trailing dot, `\052` for `*`).
- Logging: every line on stdout is valid JSON with `_msg`, `_time`, `level`, `event`; failed run ends
  with one `run_failed` line; exceptions produce a single-line `stacktrace` field; no secrets logged.
- Underscore names: ACM/DKIM-style `CNAME` owner names and targets are accepted; underscores in
  MX/SRV/NS targets are rejected.
- Hostname records: created / updated / unchanged for each of `CNAME`, `MX`, `NS`, `SRV`; MX/SRV value
  order differs → no change; hostname case or trailing dot differs → no change; existing CNAME at a
  name configured as `A` → failure.
- Config validation tests: missing `hostedZoneId`, record outside the domain, invalid hostname,
  duplicate records (also after normalisation), unknown keys (incl. `values` on `A`/`AAAA`),
  unsupported types (e.g. `TXT`, `PTR`, `CAA`), TTL out of range, empty record list, missing/empty
  `values` on hostname types, IP literal as hostname value, CNAME at apex, CNAME with multiple values,
  CNAME conflicting with another record of the same name, NS at apex, record below an NS delegation,
  SRV name without `_service._proto`, MX/SRV value out of range, MX/SRV target pointing at a CNAME.

### Container image
- Images are built and run with **Podman**, not Docker. Use `podman` in all commands, scripts, docs
  and CI; don't add Docker-specific tooling (e.g. `docker compose`, `docker buildx`).
- The build file is named `Containerfile` and must stay OCI-compliant (no Docker-only syntax).
- Multi-stage build with uv; final image contains only the virtualenv and source.
- Run as a non-root user, no shell entrypoint scripts; `ENTRYPOINT ["python", "-m", "dynamic_dns_route53"]`.

### Helm chart
- The workload is a `batch/v1` `CronJob` (no Deployment); records are provided via the ConfigMap
  described above, mounted read-only.
- `values.yaml` exposes at least: `schedule` (default `"*/5 * * * *"`), `dns` (see format above),
  `image.repository/tag/pullPolicy`, `dryRun`, `logLevel`, `aws.region`, `aws.existingSecret`,
  `serviceAccount.create/name/annotations` (for IRSA), `resources`, `nodeSelector`, `tolerations`,
  `affinity`.
- **AWS credentials:** either IRSA / pod identity (service account annotations) or `aws.existingSecret`
  – the name of a Secret created outside the chart (e.g. via External Secrets, SOPS, Sealed Secrets)
  with keys `AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY`, mounted via `envFrom`/`secretKeyRef`.
  The chart has **no** values for inline credentials and renders no Secret.
- **`dns` is empty by default** (`dns: {}`) and the schema requires `dns.domain`, `dns.hostedZoneId`
  and a non-empty `dns.records`, so rendering without real values fails instead of deploying an
  example config. The default `values.yaml` documents the format only in comments; the full example
  lives in `examples/values.yaml`. The real values live in the GitOps repo.
- Expose `dnsTimeout`, `httpTimeout`, `changeTimeout`, `ipv4LookupUrl`, `ipv6LookupUrl` as values
  and render them into the matching `DDNS_*` env vars.
- **Validate values in the chart** so invalid input fails `helm lint`/`helm template` (and the Argo CD /
  Flux sync) before anything is deployed:
  - `values.schema.json` (JSON Schema) for everything expressible there: required keys, types,
    `additionalProperties: false`, enums (record `type`, `pullPolicy`, `logLevel`), ranges (TTLs,
    MX/SRV numbers), patterns (hostnames, `hostedZoneId`, SRV owner name, cron `schedule`), and
    per-type rules via `if`/`then` (no `values` on `A`/`AAAA`, required `values` with the right item
    shape on `CNAME`/`MX`/`NS`/`SRV`, exactly one `CNAME` value).
  - Template checks with `fail` for cross-field rules the schema can't express: record name inside
    `domain`, duplicate `(name, type)`, CNAME at apex or sharing a name, NS at apex. Define them in a
    named template `ddns.validate` in `_helpers.tpl` and **include it from `configmap.yaml`** – a
    helper that no rendered template includes never runs.
  - Keep chart validation and the pydantic models consistent; the application remains the
    authoritative validator.
  - Tests: `tests/helm/valid/` (must render) and `tests/helm/invalid/` (must fail, one violated rule
    per file, named after the rule). Don't put failing fixtures in `ci/` – chart-testing (`ct`)
    treats every file there as a valid values file.
- Job settings, so failures are visible to monitoring and runs never pile up:
  - `concurrencyPolicy: Forbid`, `startingDeadlineSeconds` set.
  - Pod `restartPolicy: Never` (not `OnFailure`): each attempt gets its own pod, so logs and the
    failed pod status are kept.
  - Small `backoffLimit` (default `1`); alerting fires on the **Job** failing (`kube_job_failed` /
    `kube_job_status_failed`), not on single pod failures.
  - `failedJobsHistoryLimit` ≥ 1 (default `3`) and `successfulJobsHistoryLimit` (default `1`).
  - `activeDeadlineSeconds` larger than the sum of the application timeouts.
- Pod security: `runAsNonRoot: true`, `readOnlyRootFilesystem: true`, drop all capabilities,
  `allowPrivilegeEscalation: false`.
- Keep `Chart.yaml` `appVersion` in sync with the application version in `pyproject.toml`.
- Always run `helm lint`, `helm template` and the chart validation tests after changing the chart
  (see [Common commands](#common-commands)).
