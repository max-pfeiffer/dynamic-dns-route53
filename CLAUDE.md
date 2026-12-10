# CLAUDE.md

This file guides Claude Code when working in this repository.

## Project overview

`dynamic-dns-route53` is a small Python application that keeps DNS records for **one domain** in
**AWS Route53** up to date. Address records (`A`/`AAAA`) always point at the **current public IP
address** (dynamic DNS); hostname records (`CNAME`, `MX`, `NS`, `SRV`) point at hostnames declared in
the config file. It runs in a container and is deployed to Kubernetes via a **Helm chart** as a
**CronJob**: each run is a short-lived, one-shot execution that checks the current state and exits.

**Design goal: minimise Route53 API calls.** The current state is read via DNS, never via the Route53
API. A run where nothing changed makes **zero** Route53 API calls; a run that changes records makes
exactly **two** (`GetHostedZone` + `ChangeResourceRecordSets`).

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
4. **Find the authoritative nameservers via DNS** (no API call): query the `NS` record set of
   `domain` through the system resolver (cluster DNS) and resolve the nameserver hostnames to
   IPv4 addresses (queries go over IPv4, so clusters without IPv6 egress work). All nameservers must be Route53 nameservers (`ns-<n>.awsdns-<nn>.<com|net|org|co.uk>`);
   otherwise the domain is not delegated to Route53 and the run fails.
5. **Check via DNS:** for each configured record, issue a DNS query for `(name, type)` directly
   against those authoritative nameservers (not a caching resolver, so the answer is never stale) and
   compare the answer – values and TTL – with the desired state: the current public IP for
   `A`/`AAAA`, the configured hostname values for `CNAME`/`MX`/`NS`/`SRV`, and the configured TTL.
   Detect conflicts visible in DNS (see [Conflicts](#conflicts-with-existing-records)).
6. If every record matches: log `run_finished` and exit `0`. **No Route53 API call is made** – the run
   does not even need valid AWS credentials.
7. Otherwise (at least one record missing / `NXDOMAIN` / `NODATA`, different values, or different
   TTL) **verify the hosted zone** with one `GetHostedZone` call using the `hostedZoneId` from the
   config file (required, no lookup by name):
   - the zone exists and is a **public** zone,
   - the zone name equals `domain` (guards against a wrong `hostedZoneId`),
   - the zone's delegation set equals the nameservers found in step 4 (guarantees that the zone that
     was checked via DNS is the zone that will be written).
8. Build the change plan: one `UPSERT` per mismatched record with exactly the desired values.

**Phase 2 – apply:**

9. With `DDNS_DRY_RUN=true`, log the plan and exit `0` (steps 1–8 still run, so a dry run also
   verifies AWS access whenever there is a change).
10. Submit all changes as **one** `ChangeResourceRecordSets` batch (Route53 applies a batch
    atomically: all or nothing).
11. **Verify via DNS** instead of polling `GetChange`: re-query every changed record on **all**
    authoritative nameservers until each returns the desired values and TTL, within
    `DDNS_CHANGE_TIMEOUT` (poll interval 5 s). Timeout → fail the run (log the change id).
12. Log `run_finished` and exit `0`.

The run must be **idempotent**: running it repeatedly with an unchanged public IP and config makes no
changes in Route53 and no Route53 API calls.

Trade-off: because AWS is only contacted when something changes, broken AWS access (expired
credentials, missing IAM permission, wrong `hostedZoneId`) only surfaces at the first run with a
change. Such a run fails and alerts like any other error.

### Error handling

Errors are monitored on the Kubernetes platform (failed Jobs trigger alerts), so the application must
**always fail loudly** – never skip, degrade or partially succeed:

- Any error in any step logs a clear message (what failed, for which record, why) and exits non-zero.
  There is no "best effort" mode: e.g. if the IPv6 lookup fails, the `A` records are not updated either.
- Because phase 1 runs completely before phase 2 and the batch is atomic, a failed run leaves Route53
  unchanged – except when the verification in step 11 times out after submitting (the change may still
  be applied by Route53; log the change id).
- Errors include, among others: invalid settings or config file, IP lookup failure / invalid IP,
  domain not delegated to Route53, DNS query failures, conflicts, hosted zone not found / private /
  name or nameserver mismatch, AWS API errors (incl. `InvalidChangeBatch`), verification timeout.
- DNS query failures other than `NXDOMAIN`/`NODATA` (timeouts, `SERVFAIL`, `REFUSED`) are errors:
  retry against the other authoritative nameservers, and if all fail, fail the run – never treat an
  unreachable nameserver as "record missing".
- The IP lookup retries network errors and HTTP errors (at most 3 attempts, backoff 0.5 s, 1 s)
  within `DDNS_HTTP_TIMEOUT`; after that it fails the run. An answer that is not a valid public IP of
  the right family fails at once without retry.
- AWS calls use botocore's built-in retries (`Config(retries={"mode": "standard"})`) for throttling
  and transient errors; once those are exhausted, the run fails. No additional retry loops.
- An unreachable nameserver costs one DNS timeout per run, not one per record: within a run,
  addresses that failed are asked last. During the verification (step 11) no query waits beyond the
  `DDNS_CHANGE_TIMEOUT` deadline, a nameserver that doesn't answer is asked once per poll round,
  and the timeout error names every pending record/nameserver with the last reason seen (old values,
  missing record, DNS error).
- SIGTERM (e.g. `activeDeadlineSeconds` reached) raises `Terminated` (a `BaseException`, so no
  `except Exception` swallows it); the entrypoint logs `run_failed` and exits `143`. If it happens
  after the change was submitted, the message carries the change id.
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
- Invalid values must be caught as early as possible:
  1. In the GitOps repo's CI on the pull request: Helm schema + template checks (`helm template`)
     and the application's `--validate-only` mode.
  2. During the Argo CD / Flux sync, which renders the chart and repeats the Helm checks.
  3. At runtime, where the application validates everything again before doing anything.
- Git stores record **names, types and TTLs**, plus the hostname values of `CNAME`/`MX`/`NS`/`SRV`
  records. IP addresses are never stored in git; the application determines the IP at runtime.
- No secrets in git: AWS access comes from an IAM user whose access key is in a Secret created
  outside the chart, referenced by `aws.existingSecret`. The chart never renders credentials itself.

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
**content** of the `dns:` block, i.e. `domain`, `hostedZoneId`, … at the top level, without a `dns:` key.
The ConfigMap template also runs the chart's cross-field validation:

```yaml
# templates/configmap.yaml
{{- include "ddns.validate" . }}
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
does this by default), each naming the offending record (`name`/`type`) and the reason. Field errors
are reported first; the rules spanning several records run once all fields are valid. Duplicate keys
in the YAML file are an error.

General rules:
- `domain` must be a valid DNS name (normalised like record names); `hostedZoneId` must look like a
  Route53 zone id (1–32 uppercase letters/digits, usually starting with `Z`; strip an optional
  `/hostedzone/` prefix).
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
  type in the config may have the same name; the target must not equal the record's own name; no
  loops between configured `CNAME`s (follow the chain within the config, e.g. `a → b → a` is an error).
- `NS`: not allowed at the zone apex (Route53 manages the apex NS set); no other record in the config
  may exist at or below a delegated name (it would be hidden by the delegation) – **except glue**:
  `A`/`AAAA` records whose name is one of that `NS` record's values (in-bailiwick nameservers, e.g.
  `ns1.lab.example.com` for the delegation `lab.example.com`). Glue records get the current public IP
  like every other address record. No wildcard name (Route53 rejects `*` in NS names), and no value
  equal to the delegated name itself (its glue would sit at the delegation point, which the DNS
  check can't read back), so glue is always strictly below the delegated name.
- `MX`: `preference` 0–65535.
- `SRV`: owner name must start with `_<service>._<proto>.` – any protocol label is accepted (e.g.
  `_tcp`, `_udp`, `_tls`, `_sctp`), both labels must start with `_`;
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
  not be counted as the record's value.
- The response must be authoritative (`AA` flag set). A non-authoritative answer – e.g. a referral
  because the name lies below a subdomain delegated manually in Route53 – fails the run.
- Exceptions – Route53 answers with a referral (no `AA`) for names at or below a delegation:
  - `NS` records below the apex: read the delegation from the authority section of the referral.
  - Glue `A`/`AAAA` records: read them from the additional section of the referral.
- TTL counts as a mismatch too; authoritative answers return the configured TTL, so compare exactly.
- A wildcard record is checked by querying the literal `*.` name.
- Known limitation – wildcard synthesis: for a name that does not exist but is covered by a
  wildcard in the zone, Route53 synthesizes the answer from the wildcard under the queried name
  (RFC 4592). Without DNSSEC this can't be told apart from a real record, so
  - a configured record under a wildcard with the same type, values and TTL is reported
    `unchanged` and never actually created (it resolves via the wildcard; if the wildcard is removed,
    it is created by the next run),
  - a configured non-`CNAME` record under a wildcard `CNAME` is reported as a CNAME conflict and the
    run fails, although creating it would be allowed.

  Documented in the README; don't try to work around it with extra Route53 API calls.

### Conflicts with existing records

There is no separate conflict check via the Route53 API (it would cost extra API calls). Conflicts
are detected in two ways, both failing the run:

1. **Via DNS (phase 1, free):** a configured non-`CNAME` record whose query returns a `CNAME` at
   that exact name (see above) is a conflict – fail before contacting AWS.
2. **Via Route53 (phase 2):** all other conflicts – a configured `CNAME` at a name that holds other
   record types, an existing alias record or routing-policy record set (`SetIdentifier`) of the same
   name and type – are rejected by Route53 with `InvalidChangeBatch`. Because the batch is atomic,
   nothing is changed. Log Route53's error message (it names the conflicting record) and fail.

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
- `dnspython` for DNS queries (nameserver discovery and authoritative queries)
- `pydantic` for the config file schema, `pydantic-settings` for environment variables, `PyYAML` to read the file
- `pytest` + `moto` for tests (mock AWS, never hit real Route53 in tests); DNS queries are stubbed
- `ruff` for linting and formatting, `ty` for type checking
- `pre-commit` for git hooks (dev dependency, run via `uv run pre-commit`)
- Podman for building and running container images (multi-stage build, slim base image, runs as non-root)
- Helm 3 chart deploying a Kubernetes `CronJob`; chart README generated with
  [helm-docs](https://github.com/norwoodj/helm-docs)
- GitHub Actions for CI and releases; release-please for versioning; image and Helm chart (OCI) are
  published to **GHCR** only

## Repository layout (target)

```
.
├── .github/workflows/
│   ├── ci.yml             # checks on PRs and main, see "CI"
│   └── release.yml        # release-please + publish image and chart to GHCR, see "Release"
├── .github/scripts/check_release_version.py  # all versions equal (pre-commit hook, release jobs)
├── release-please-config.json
├── .release-please-manifest.json
├── CHANGELOG.md           # GENERATED by release-please
├── README.md              # project README
├── .pre-commit-config.yaml
├── src/dynamic_dns_route53/
│   ├── __init__.py
│   ├── __main__.py        # entrypoint: python -m dynamic_dns_route53
│   ├── settings.py        # runtime settings from env vars (pydantic-settings)
│   ├── models.py          # pydantic models + record validation
│   ├── config.py          # load + validate the YAML config file
│   ├── ip_lookup.py       # determine current public IP
│   ├── desired.py         # desired state per record in canonical presentation format
│   ├── dns_check.py       # find authoritative nameservers, query + compare, verify after change
│   ├── route53.py         # GetHostedZone check, ChangeResourceRecordSets, API call counter
│   ├── sync.py            # one run: phase 1 (read-only) and phase 2 (apply), side effects injectable
│   ├── errors.py          # exception hierarchy (DdnsError and subclasses)
│   └── logs.py            # JSON log formatter (not logging.py: avoid shadowing the stdlib module)
├── tests/
│   └── helm/
│       ├── run.sh         # chart validation tests, exits non-zero on any unexpected result
│       ├── valid/         # values files that must render
│       └── invalid/       # values files that must fail (one rule violation each)
├── examples/
│   ├── records.yaml       # sample config file for local runs
│   └── values.yaml        # sample Helm values incl. a full dns block
├── Containerfile          # built with podman
├── .containerignore       # build inputs whitelist
├── pyproject.toml
├── uv.lock
└── helm/dynamic-dns-route53/
    ├── Chart.yaml
    ├── README.md            # GENERATED by helm-docs – never edit by hand
    ├── README.md.gotmpl     # helm-docs template (edit this instead)
    ├── values.yaml
    ├── values.schema.json   # JSON Schema validation of values
    ├── ci/                  # ONLY valid values files, at least one (chart-testing renders each one)
    └── templates/
        ├── _helpers.tpl     # incl. "ddns.validate" (cross-field checks with fail)
        ├── configmap.yaml   # renders .Values.dns into records.yaml, includes ddns.validate
        └── cronjob.yaml     # mounts the ConfigMap at /config
```

## Runtime settings (environment variables)

Runtime behaviour is configured via environment variables (prefix `DDNS_`), set by the Helm chart.
The DNS records themselves are **not** env vars – they come from the config file. Settings are
validated too (URLs must be `https`, timeouts > 0, log level one of the standard names); invalid
settings fail the run before anything else happens. Unknown `DDNS_*` variables are an error as well, so
a typo like `DDNS_DRYRUN` fails instead of being ignored.

| Variable                 | Description                                                         | Default |
|--------------------------|---------------------------------------------------------------------|---------|
| `DDNS_CONFIG_FILE`       | Path to the records config file                                     | `/config/records.yaml` |
| `DDNS_IPV4_LOOKUP_URL`   | Service returning the public IPv4 as plain text                     | `https://checkip.amazonaws.com` |
| `DDNS_IPV6_LOOKUP_URL`   | Service returning the public IPv6 as plain text                     | `https://api6.ipify.org` |
| `DDNS_DNS_TIMEOUT`       | Timeout in seconds per DNS query                                    | `5` |
| `DDNS_HTTP_TIMEOUT`      | Total timeout in seconds per public IP lookup (IPv4, IPv6), incl. retries | `10` |
| `DDNS_CHANGE_TIMEOUT`    | Max seconds until all nameservers serve the change (step 11)        | `180` |
| `DDNS_DRY_RUN`           | Log intended changes without applying them                          | `false` |
| `DDNS_LOG_LEVEL`         | Log level                                                           | `INFO`  |

AWS credentials and region use the standard boto3 chain (`AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`,
set by the chart from `aws.existingSecret`); no region is needed. Create the boto3 client lazily – only
when step 7 is reached. Never hard-code credentials, and never log secrets.

Minimal IAM permissions required (scoped to the single hosted zone ARN):
`route53:GetHostedZone` and `route53:ChangeResourceRecordSets`. No `ListHostedZones*`,
`ListResourceRecordSets` or `GetChange`. The policy is scoped to the hosted zone only, deliberately
without record name / type conditions, so it doesn't have to follow every change of the records.
The README documents the policy and the IAM user setup; keep it in sync when the needed
permissions change.

### Validate-only mode

`python -m dynamic_dns_route53 --validate-only` loads and validates settings and the config file
(phase 1, steps 1–2) and exits – no network access, no AWS credentials needed. Intended for CI, e.g.
in the GitOps repo against the `dns` block extracted from `values.yaml`:

```bash
yq '.dns' values.yaml > records.yaml
podman run --rm -v "$PWD/records.yaml:/config/records.yaml:ro,Z" dynamic-dns-route53:dev --validate-only
```

The entrypoint accepts this single command-line flag (parsed with `argparse`); all other behaviour is
configured via environment variables.

### Network requirements

The pod needs outbound access to:
- the cluster DNS (nameserver discovery for `domain` and the nameservers' own hostnames),
- DNS (UDP **and** TCP port 53) to the Route53 nameservers (`ns-*.awsdns-*`),
- HTTPS to the IP lookup services and the Route53 / STS API endpoints.

Document this in the chart README (via `README.md.gotmpl`) for clusters with an egress
`NetworkPolicy` / `CiliumNetworkPolicy`.

## Logging

Logs go to **stdout** as **JSON lines** (one JSON object per line, nothing else on stdout). In the
production cluster they are collected by **vlagent** (VictoriaLogs collector, chart
`victoria-logs-collector`, default collector settings) and stored in **VictoriaLogs**; see the Logging
section of the `production-kubernetes-cluster-gitops` repo. The field names below match that setup, so
no collector change is needed:

| Field     | Content                                                                                   |
|-----------|-------------------------------------------------------------------------------------------|
| `msg`     | human-readable message, never empty – vlagent maps it to `_msg` (it reads `message`, `msg` or `log`) |
| `time`    | timestamp, RFC 3339 in UTC with milliseconds, e.g. `2026-12-09T10:15:00.123Z` – vlagent maps it to `_time` (it reads `time`, `ts` or `timestamp`) |
| `level`   | lowercase: `debug` / `info` / `warning` / `error` / `critical` – the Grafana dashboard "Explorer for Kubernetes logs" filters on `level`, and VictoriaLogs treats `INFO` and `info` as different values |
| `logger`  | Python logger name                                                                        |
| `event`   | stable machine-readable event key, see the list below                                      |

Events: `config_valid`, `public_ip`, `ip_lookup_retry` (warning), `nameservers_found` (debug),
`record_unchanged`, `record_created`, `record_updated`, `record_dry_run`, `change_submitted`,
`run_finished`, `run_failed`.

The `run_finished` summary carries `records_unchanged`, `records_created`, `records_updated`,
`records_dry_run`, `route53_api_calls`, `change_id`, `dry_run`, `mode` and `duration_ms`. In sync
mode, `run_failed` carries `route53_api_calls` too, and `change_id` once a change was submitted.

`record_created` / `record_updated` are logged as soon as Route53 accepted the change batch (after
`change_submitted`), before the verification via DNS – so a failed verification still shows what
was written. Whether all nameservers serve it is reported by `run_finished` / `run_failed`.

Context fields, only when relevant: `record_name`, `record_type`, `action`
(`unchanged`/`create`/`update`/`dry_run`), `old_values`, `new_values`, `ttl`, `hosted_zone_id`,
`change_id`, `dry_run`, `route53_api_calls`, `duration_ms`, `mode` (`sync` / `validate_only`),
`config_file`, `record_count`, `error_count`, `error_type`, `error`, `stacktrace`.

Rules:
- Don't emit `_msg`, `_time`, `_stream`, `source` or any `kubernetes.*` field: vlagent sets the
  stream fields (`kubernetes.container_name`, `kubernetes.pod_name`, `kubernetes.pod_namespace`) and
  Pod labels from Kubernetes metadata, and `source` is used for the Talos logs.
- Keep it **flat**: top-level scalar fields only (lists as JSON-encoded strings or comma-separated),
  so queries like `record_name:home.example.com` stay simple.
- **Single line per entry:** vlagent does not join multiline log entries. Exceptions go into the
  `stacktrace` field as one string (newlines escaped by JSON) – never print a raw traceback.
- Use stable field names and `event` values – alerts and queries depend on them; treat a rename as
  a breaking change.
- Every run ends with exactly one summary line: `event=run_finished` (level `info`, counts per action
  and `route53_api_calls`) or `event=run_failed` (level `error`) – also when the pod is terminated
  with SIGTERM.
- Implement with a small custom `logging.Formatter` (stdlib only, `json.dumps`), configured once in
  the entrypoint; silence boto3/botocore/urllib3 below `WARNING` unless `DDNS_LOG_LEVEL=DEBUG`.
- Never log secrets or AWS credentials.

## Common commands

```bash
uv sync                                   # install dependencies
uv run pre-commit install                 # install git hooks
uv run pre-commit run --all-files         # run all hooks (same as CI)
DDNS_CONFIG_FILE=examples/records.yaml DDNS_DRY_RUN=true \
  uv run python -m dynamic_dns_route53    # run locally (AWS creds only needed if records differ)
uv run pytest                             # run tests
uv run ruff check . && uv run ruff format . # lint + format
uv run ty check                           # type check

podman build -t dynamic-dns-route53:dev .
podman build --platform linux/amd64 -t dynamic-dns-route53:dev .   # cluster arch differs from host (e.g. Apple Silicon)
podman run --rm -v "$PWD/examples:/config:ro,Z" --env-file .env dynamic-dns-route53:dev

helm lint helm/dynamic-dns-route53 -f examples/values.yaml      # default values alone fail (dns is empty)
helm template ddns helm/dynamic-dns-route53 -f examples/values.yaml
tests/helm/run.sh                         # chart validation tests (valid must render, invalid must fail)
uv run pre-commit run helm-docs --all-files  # regenerate helm/dynamic-dns-route53/README.md
```

Deployment to clusters happens through the GitOps repo (Argo CD / Flux), not via `helm upgrade` by hand.

## CI

GitHub Actions (`.github/workflows/ci.yml`) runs on every pull request and push to `main`. **All
pre-commit hooks and all tests must run in CI**; a failing job blocks the merge.

Jobs:
- **pre-commit:** `uv run pre-commit run --all-files --show-diff-on-failure` – exactly the hooks of
  `.pre-commit-config.yaml`, so local hooks and CI can't drift apart.
- **tests:** `uv run pytest`.
- **helm** (matrix Helm 3 and Helm 4): `helm lint` with `examples/values.yaml`, default values must
  not render, `tests/helm/run.sh`, and (Helm 3) chart-testing `ct lint` (renders the files in `ci/`).
- **image:** `podman build` of the `Containerfile`, then a smoke test:
  `podman run … --validate-only` against `examples/records.yaml`.

`.pre-commit-config.yaml` contains at least:
- `ruff` (lint) and `ruff-format`,
- `ty check` (local hook via `uv run`),
- `uv-lock` (lockfile in sync with `pyproject.toml`),
- standard hygiene hooks: `check-yaml` (excluding `helm/*/templates/`), `check-json`,
  `end-of-file-fixer`, `trailing-whitespace`, `check-merge-conflict`,
- `helm lint` (local hook, with `examples/values.yaml`),
- `helm-docs` (`norwoodj/helm-docs`, generates `helm/dynamic-dns-route53/README.md`); since the hook
  rewrites the file, a stale chart README fails CI,
- `actionlint` for the workflow files,
- `conventional-pre-commit` (`commit-msg` stage) – commit messages must be Conventional Commits,
  release-please derives versions and the changelog from them. CI checks the PR title too (squash
  merges use it as the commit message).

Slow checks (pytest, image build, chart-testing) are CI jobs, not pre-commit hooks. When adding a tool
or check, add it to `.pre-commit-config.yaml` or a CI job – never only locally.

## Release

Releases are fully automated with
[release-please](https://github.com/googleapis/release-please-action) and **Conventional Commits**
(`feat:`, `fix:`, `chore:`, `feat!:` / `BREAKING CHANGE:` …). Nobody bumps versions, writes the
changelog or creates tags by hand.

Everything is published to the **GitHub Container Registry (GHCR)** only – no Docker Hub or other
registries:

| Artifact      | Location                                                         | Pulled as                                              |
|---------------|------------------------------------------------------------------|--------------------------------------------------------|
| Image         | `ghcr.io/max-pfeiffer/dynamic-dns-route53`                       | `ghcr.io/max-pfeiffer/dynamic-dns-route53:X.Y.Z`       |
| Helm chart    | **OCI** `ghcr.io/max-pfeiffer/charts`                            | `oci://ghcr.io/max-pfeiffer/charts/dynamic-dns-route53 --version X.Y.Z` |

The chart is published as an **OCI artifact** (`helm push`), not as a classic `index.yaml` repository
on GitHub Pages (`chart-releaser`): OCI is Helm's current default, authenticates with the workflow's
`GITHUB_TOKEN` (no extra secret), shows up as a package on the GitHub repository, and is supported by
Argo CD and Flux (`OCIRepository` / `HelmRepository` with `type: oci`).

### Versioning

- One version for everything: `pyproject.toml` `version` = the project's entry in `uv.lock` =
  `Chart.yaml` `version` = `Chart.yaml` `appVersion` = git tag `vX.Y.Z` = image tag = chart version.
  The pre-commit hook `versions-in-sync` (`.github/scripts/check_release_version.py`) enforces it.
- release-please (`release-type: python`) bumps them together; `release-please-config.json`
  `extra-files`:
  - `uv.lock` via a TOML JSONPath filter on the package name (otherwise `uv lock --check` fails on
    every release PR),
  - `Chart.yaml` and the generated chart `README.md` via the `generic` updater: it only replaces
    versions on lines marked `# x-release-please-version` or inside
    `<!-- x-release-please-start-version -->` … `<!-- x-release-please-end -->` blocks (the YAML
    updater would reformat `Chart.yaml`). The blocks come from `README.md.gotmpl`, so the README stays
    exactly what helm-docs generates. Keep every version string of the chart README inside such a
    block, at most one version per line (the updater replaces only the first match per line) – that
    is why the chart README has no version badges.
- `.release-please-manifest.json` holds the last released version (`0.0.0` before the first
  release). `CHANGELOG.md` is generated by release-please and excluded from the pre-commit hooks.
- Semantic versioning from the commit types: `fix:` → patch, `feat:` → minor, breaking → major.
  Changes to the chart values or the config file format that require changes in the GitOps repo are
  breaking.

### Workflow `.github/workflows/release.yml`

Runs on every push to `main`:

1. **release-please** opens/updates a release PR with the version bump and `CHANGELOG.md`. Merging
   that PR creates the tag `vX.Y.Z` and the GitHub Release.
2. All publish jobs run **in the same workflow**, conditioned on release-please's
   `release_created` output. (Tags and releases created with `GITHUB_TOKEN` do **not** trigger other
   workflows, so a separate `on: push: tags` workflow would never run.)
3. **Image:** build with **Podman** for `linux/amd64` and `linux/arm64`
   (`podman build --platform linux/amd64,linux/arm64 --manifest …`, arm64 via QEMU from the
   `qemu-user-binfmt` apt package, not `docker/setup-qemu-action`), smoke-test `--validate-only` on
   both architectures, `podman login
   ghcr.io` with `GITHUB_TOKEN` (job permission `packages: write`), and push the manifest list to
   `ghcr.io/max-pfeiffer/dynamic-dns-route53` with the tags `X.Y.Z`, `X.Y`, `X` and `latest`
   (`podman manifest push --all`). Set the OCI label
   `org.opencontainers.image.source=https://github.com/max-pfeiffer/dynamic-dns-route53` in the
   `Containerfile`, so GHCR links the package to the repository. No Docker CLI, no `docker/*` build
   actions.
4. **Helm chart:** `helm package` and `helm push` to `oci://ghcr.io/max-pfeiffer/charts`
   (`helm registry login ghcr.io` with `GITHUB_TOKEN`). The chart is pushed after the image, so a
   published chart never references a missing image.
5. **Signing:** sign the image (by digest) and the chart with **cosign keyless** (GitHub OIDC, job
   permission `id-token: write`), so consumers can verify both came from this repository's workflow.

Each publish job first re-checks that the tag matches the versions in `pyproject.toml` and
`Chart.yaml`, and fails otherwise. The CI checks of `ci.yml` must have passed on the release commit
(branch protection on `main` requires them, and release PRs go through the same checks).

### Secrets and one-time setup

- Publishing needs no secret: the publish jobs authenticate with the workflow's `GITHUB_TOKEN`.
- release-please authenticates as a **GitHub App** (the release bot), because PRs opened with
  `GITHUB_TOKEN` don't trigger the CI checks – with branch protection the release PR could then
  never be merged. The `release-please` job mints a short-lived token with
  `actions/create-github-app-token` (`permission-contents: write`, `permission-pull-requests: write`;
  the job itself has `permissions: {}`) from two repository secrets:
  - `RELEASE_BOT_CLIENT_ID`: the App's client ID,
  - `RELEASE_BOT_PRIVATE_KEY`: a private key of the App (PEM).

  The App needs the repository permissions *Contents* and *Pull requests* read/write and must be
  installed on this repository. There is no fallback to `GITHUB_TOKEN`: without the secrets the
  workflow fails.
- The GHCR packages – `dynamic-dns-route53` (image) and `charts/dynamic-dns-route53` (chart) – are
  published by this public repository's workflow and are public from the first release on; no
  manual visibility change is needed.
- Branch protection on `main`: require the `ci.yml` checks and pull requests.

The chart's `image.repository` defaults to `ghcr.io/max-pfeiffer/dynamic-dns-route53`, `image.tag`
defaults to `Chart.appVersion`. The project `README.md` shows the install command with the OCI chart
URL and links to the chart README for the Helm values instead of duplicating them.

### Consuming the chart in the GitOps repo

Argo CD Application (`production-kubernetes-cluster-gitops`), chart from GHCR via OCI:

```yaml
source:
  repoURL: ghcr.io/max-pfeiffer/charts   # OCI, no https:// prefix
  chart: dynamic-dns-route53
  targetRevision: X.Y.Z
  helm:
    valuesObject:
      dns: { ... }
```

Depending on the Argo CD version, the OCI repository must be declared once as a Helm repository with
`enableOCI: "true"` (repository Secret); check the Argo CD docs of the installed version.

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
  address, no IPv4-mapped IPv6) before writing it to DNS. The lookup uses the stdlib (`urllib`, no
  extra HTTP dependency), reads at most 128 bytes and follows redirects only to `https` URLs.
- Load YAML only with a `SafeLoader`; `config.py` uses a `SafeLoader` subclass that also rejects
  duplicate keys (plain `safe_load` silently keeps the last one).

### Tests
- Every behaviour change needs a test. Use `moto` to mock Route53, stub the DNS resolver and the IP lookup.
- **Route53 API call budget:** assert the number of API calls (count via a botocore event hook or
  stubber): all records match → **0** calls (no client is even created); changes → exactly
  `GetHostedZone` + `ChangeResourceRecordSets`; dry run with changes → only `GetHostedZone`.
- Cover at least: DNS answer missing (`NXDOMAIN`/`NODATA`) → created, IP changed → updated,
  TTL changed → updated, multiple IPs in the answer → updated to the single current IP,
  DNS answer matches → no Route53 call, dry-run, DNS query timeout/`SERVFAIL` on all nameservers
  → failure (no upsert), invalid IP from lookup service → failure, IPv6 lookup only when an `AAAA`
  record exists, no IP lookup at all for a hostname-only config, records of other names/types in the
  zone stay untouched, manually changed values are overwritten.
- Nameserver discovery: `NS` of `domain` not Route53 → failure; NS lookup fails → failure.
- Failure paths (each → non-zero exit and **no** `ChangeResourceRecordSets` call): IPv6 lookup fails
  while IPv4 succeeds, hosted zone not found, private zone, zone name ≠ `domain`, delegation set ≠
  discovered nameservers, CNAME found via DNS at a name configured as another type, invalid settings.
- `InvalidChangeBatch` from Route53 (conflict) → non-zero exit, Route53's message logged.
- Verification after change: all nameservers serve the new values → success; one nameserver keeps
  the old value until `DDNS_CHANGE_TIMEOUT` → failure with change id logged.
- `--validate-only`: valid config → exit 0, invalid config → non-zero, and no network/AWS calls.
- DNS answers: `A` query at a name holding a CNAME (chased target IPs in the answer) → conflict →
  failure; non-authoritative answer → failure; NS referral read correctly.
- Logging: every line on stdout is valid JSON with `msg`, `time`, lowercase `level`, `event`; no
  `_msg`/`_time`/`kubernetes.*` fields; failed run ends with one `run_failed` line; exceptions produce
  a single-line `stacktrace` field; no secrets logged.
- Underscore names: ACM/DKIM-style `CNAME` owner names and targets are accepted; underscores in
  MX/SRV/NS targets are rejected.
- Hostname records: created / updated / unchanged for each of `CNAME`, `MX`, `NS`, `SRV`; MX/SRV value
  order differs → no change; hostname case or trailing dot differs → no change.
- Config validation tests: missing `hostedZoneId`, record outside the domain, invalid hostname,
  duplicate records (also after normalisation), unknown keys (incl. `values` on `A`/`AAAA`),
  unsupported types (e.g. `TXT`, `PTR`, `CAA`), TTL out of range, empty record list, missing/empty
  `values` on hostname types, IP literal as hostname value, CNAME at apex, CNAME with multiple values,
  CNAME conflicting with another record of the same name, CNAME loop, NS at apex, wildcard NS, NS value equal
  to its own name, record below an NS delegation (rejected) vs. glue record (accepted), SRV with any protocol label (accepted), SRV name without `_service._proto`, MX/SRV value out of range, MX/SRV target pointing
  at a CNAME.

### Container image
- Images are built and run with **Podman**, not Docker. Use `podman` in all commands, scripts, docs
  and CI; don't add Docker-specific tooling (e.g. `docker compose`, `docker buildx`).
- The build file is named `Containerfile` and must stay OCI-compliant (no Docker-only syntax).
- Multi-stage build with uv (pinned `ghcr.io/astral-sh/uv` image, same version as the uv pre-commit
  hook); dependencies are installed in their own layer before the source. The final image
  (`python:3.15-slim`) contains only the virtualenv with the package installed non-editable – no uv,
  no source tree. `.containerignore` whitelists the build inputs.
- Fixed non-root user `ddns` with UID/GID 10001 (numeric `USER`, so Kubernetes can verify
  `runAsNonRoot`); no bytecode writes at runtime, so a read-only root filesystem works.
- The CI job `container image` builds the image and smoke-tests `--validate-only` with Kubernetes-like
  restrictions (`--read-only`, `--cap-drop=all`, `no-new-privileges`) and `--network=none`.
- Run as a non-root user, no shell entrypoint scripts; `ENTRYPOINT ["python", "-m", "dynamic_dns_route53"]`.
- Volume mounts in docs and scripts use `:Z` (SELinux hosts, e.g. Fedora).

### Helm chart
- The workload is a `batch/v1` `CronJob` (no Deployment); records are provided via the ConfigMap
  described above, mounted read-only.
- `values.yaml` exposes at least: `schedule` (default `"*/5 * * * *"`), `dns` (see format above),
  `image.repository/tag/digest/pullPolicy` (a set `digest` renders `repository@digest` and
  ignores `tag`, so GitOps can pin the signed image), `dryRun`, `logLevel`, `aws.existingSecret`, `resources`,
  `nodeSelector`, `tolerations`,
  `affinity`.
- Values beyond the list above: `timeZone`, `imagePullSecrets`, `job.*` (`startingDeadlineSeconds`,
  `backoffLimit`, `activeDeadlineSeconds`, `successfulJobsHistoryLimit`, `failedJobsHistoryLimit`),
  `podAnnotations`, `podLabels`.
- `aws.existingSecret` is mapped with explicit `secretKeyRef`s, not `envFrom`: other keys of the
  Secret must not become environment variables (unknown `DDNS_*` variables fail the run).
- The JSON schema uses draft-07 (supported by Helm 3 and 4). CI tests the chart with Helm 3 (bundled
  with Argo CD / Flux) and Helm 4; keep both working.
- Pod template carries the standard labels (`app.kubernetes.io/name`, `app.kubernetes.io/instance`);
  vlagent attaches Pod labels to every log entry, so logs are filterable by them.
- **AWS credentials:** only via `aws.existingSecret` (required by the schema) – the name of a Secret
  created outside the chart (e.g. via External Secrets, SOPS, Sealed Secrets) with the keys
  `AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY` of the least-privilege IAM user (see README).
  The chart renders no Secret and no ServiceAccount (no IRSA / pod identity – the target cluster
  is not EKS); pods run with `automountServiceAccountToken: false`, the app doesn't use the
  Kubernetes API, and with `enableServiceLinks: false`: service environment variables of a Service
  named `ddns*` in the namespace would be unknown `DDNS_*` variables and fail every run.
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
    `domain`, duplicate `(name, type)`, CNAME at apex or sharing a name, NS at apex, NS value equal to
    its own name, records below a delegation (except glue). The schema rejects wildcard NS names. Define them in a
    named template `ddns.validate` in `_helpers.tpl` and **include it from `configmap.yaml`** (see the
    example above) – a helper that no rendered template includes never runs.
  - Keep chart validation and the pydantic models consistent; the application remains the
    authoritative validator.
  - Tests: `tests/helm/valid/` (must render; each `# expect: <text>` line must appear in the
    rendered output) and `tests/helm/invalid/` (must fail, one violated rule
    per file, named after the rule, with a first line `# expect: <part of the error message>`), run
    by `tests/helm/run.sh`; a file that fails with another message counts as a failure. Don't put failing fixtures in `ci/` –
    chart-testing (`ct`) treats every file there as a valid values file. `ci/` must contain at least
    one valid file, otherwise `ct lint` renders the empty default `dns` and fails.
- Job settings, so failures are visible to monitoring and runs never pile up:
  - `concurrencyPolicy: Forbid`, `startingDeadlineSeconds` set.
  - Pod `restartPolicy: Never` (not `OnFailure`): each attempt gets its own pod, so logs and the
    failed pod status are kept.
  - Small `backoffLimit` (default `1`); alerting fires on the **Job** failing (`kube_job_failed` /
    `kube_job_status_failed`), not on single pod failures.
  - `failedJobsHistoryLimit` ≥ 1 (default `3`) and `successfulJobsHistoryLimit` (default `1`).
  - `activeDeadlineSeconds` default `600`. It limits the whole Job, all attempts together, so a
    check in `ddns.validate` fails if it is not larger than (`backoffLimit` + 1) ×
    (`httpTimeout` × 2 (IPv4 + IPv6) + `changeTimeout` + 60 s margin for the DNS queries) (an
    unreachable nameserver costs one `dnsTimeout` per run and the verification never waits past
    `changeTimeout`, so DNS needs no per-record budget). If the deadline is hit anyway, the SIGTERM
    still produces a `run_failed` line.
- Pod security: `runAsNonRoot: true`, `readOnlyRootFilesystem: true`, drop all capabilities,
  `allowPrivilegeEscalation: false`, `seccompProfile: RuntimeDefault` (restricted Pod Security Standard).
- **Chart docs are generated by helm-docs:** document every value in `values.yaml` with a `# --`
  comment directly above it (helm-docs format, incl. `# @default --` where the real default is
  computed in a template). Prose (installation, AWS/IAM setup, network requirements, GitOps example)
  goes into `README.md.gotmpl`. Never edit the generated `README.md`; regenerate it with the
  `helm-docs` pre-commit hook and commit it together with the change.
- Keep `Chart.yaml` `appVersion` in sync with the application version in `pyproject.toml`.
- Always run `helm lint`, `helm template` and `tests/helm/run.sh` after changing the chart; the
  pre-commit hooks run `helm lint` and helm-docs.
