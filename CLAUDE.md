# CLAUDE.md

This file guides Claude Code when working in this repository.

## Project overview

`dynamic-dns-route53` is a small Python application that keeps DNS records for **one domain** in
**AWS Route53** up to date. Address records (`A`/`AAAA`) always point at the **current public IP
address** (dynamic DNS); hostname records (`CNAME`, `MX`, `NS`, `SRV`) point at hostnames declared in
the config file. It runs in a container and is deployed to Kubernetes via a **Helm chart** as a
**CronJob**: each run is a short-lived, one-shot execution that checks the current state and exits.

### What a single run does

1. Load settings from environment variables and the DNS records from the config file (`DDNS_CONFIG_FILE`).
2. Validate the config file; abort with a clear error if it is invalid.
3. Determine the current public IP address(es) – IPv4 only if any `A` record is configured, IPv6 only
   if any `AAAA` record is configured. Validate the result with the `ipaddress` module.
4. Use the `hostedZoneId` from the config file (required, no lookup by name) and fetch the zone's
   authoritative nameservers via `GetHostedZone` (delegation set).
5. **Check via DNS first:** for each configured record, issue a DNS query for `(name, type)` directly
   against the zone's authoritative Route53 nameservers (not a caching resolver, so the answer is never
   stale) and compare the answer – values and TTL – with the desired state: the current public IP for
   `A`/`AAAA`, the configured hostname values for `CNAME`/`MX`/`NS`/`SRV`, and the configured TTL.
6. Only if there is a mismatch (record missing / `NXDOMAIN` / `NODATA`, different values, or different
   TTL): `UPSERT` the record via `ChangeResourceRecordSets` with exactly the desired values. Batch all
   changes for the run into one change request and wait for it to reach `INSYNC` (`GetChange`). If
   there is no mismatch, do nothing – no Route53 write API call is made.
7. Log what happened and exit with `0` on success, non-zero on failure (so the Kubernetes Job reports failure).

The run must be **idempotent**: running it repeatedly with an unchanged public IP and config makes no
changes in Route53.

The public IP lookup (step 3) is skipped entirely when the config contains only hostname records.

DNS query failures other than `NXDOMAIN`/`NODATA` (timeouts, `SERVFAIL`, `REFUSED`) are errors: retry
against the other authoritative nameservers, and if all fail, fail the run – never treat an unreachable
nameserver as "record missing".

## DNS record management via GitOps

The records to manage are declared in the Helm values file, which lives in a GitOps repository and is
deployed by Argo CD or Flux:

```
GitOps repo (values.yaml)  ──Argo CD / Flux──▶  ConfigMap (records.yaml)  ──mounted──▶  CronJob pod
```

- Changing DNS means editing `values.yaml` and opening a pull request. After the merge, the GitOps tool
  syncs the ConfigMap and the next CronJob run applies the change. No manual `kubectl`/`helm` calls.
- Git stores record **names, types and TTLs**, plus the hostname values of `CNAME`/`MX`/`NS`/`SRV`
  records. IP addresses are never stored in git; the application determines the IP at runtime.
- No secrets in git: AWS access comes from IRSA / pod identity or an `existingSecret` reference.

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
`/config/records.yaml`:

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
whole run (nothing is applied). Error messages name the offending record (`name`/`type`) and the reason.

General rules:
- `type` must be one of `A`, `AAAA`, `CNAME`, `MX`, `NS`, `SRV`; any other value (including valid
  Route53 types like `TXT` or `PTR`) is rejected with a message listing the supported types.
- Every record name must equal `domain` or be a subdomain of it (a single leading `*.` wildcard label
  is allowed) – reject anything else.
- Names must be valid DNS hostnames: labels 1–63 chars, total ≤ 253 chars, letters/digits/hyphens,
  no leading/trailing hyphen (SRV owner names additionally allow the leading `_service._proto` labels).
- Normalise names and hostname values: lowercase, strip trailing dot (add it back only when talking
  to Route53/DNS).
- No duplicate `(name, type)` pairs (checked after normalisation); no duplicate values within a record.

Hostname values (`CNAME`/`NS` values, MX `host`, SRV `target`):
- Must be valid hostnames (same rules as names); they may be outside `domain`.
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
- TTL (`defaultTtl` and per-record `ttl`) within 60–86400.
- `domain` must be a valid DNS name; `hostedZoneId` must look like a Route53 zone id (`Z` + uppercase
  alphanumerics; strip an optional `/hostedzone/` prefix).
- Accept the camelCase keys used in `values.yaml` (pydantic aliases); unknown keys (e.g. `values` on
  an `A` record, or a typo inside an MX/SRV value) are an error (`extra="forbid"` on every model) so
  typos in the GitOps repo fail fast.

### Comparing DNS answers with the desired state

- `A`/`AAAA`: the desired state is exactly one IP (current public IPv4 / IPv6); an answer with more
  than one IP is a mismatch. Compare IPs as `ipaddress` objects (not strings), so differing IPv6
  notations are equal.
- `CNAME`/`MX`/`NS`/`SRV`: compare the answer's rdata with the configured values as **sets** (order
  does not matter), with hostnames normalised (lowercase, absolute) on both sides.
- Query the configured type itself (e.g. `CNAME` for a CNAME record). If a configured `A`/`AAAA`/`MX`/
  `SRV`/`NS` name already holds a `CNAME` in the zone, fail with a clear error – Route53 would reject
  the upsert anyway.
- For `NS` records below the apex, read the delegation from the authority section of the referral
  returned by the parent zone's nameservers.
- TTL counts as a mismatch too; authoritative answers return the configured TTL, so compare exactly.
- A wildcard record is checked by querying the literal `*.` name.

### Ownership / deletion

The application **only creates and updates** the records listed in the config file. It never deletes
records and never touches other records in the hosted zone (e.g. manually managed TXT records).
Removing an entry from `values.yaml` therefore leaves the record in Route53; delete it manually if needed.

Possible later extension (not implemented, don't add unless asked): write a TXT ownership marker next
to each managed record (external-dns style) and delete only records carrying that marker.

## Tech stack

- Python 3.15.2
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
├── examples/records.yaml  # sample config file for local runs
├── Containerfile          # built with podman
├── pyproject.toml
├── uv.lock
└── helm/dynamic-dns-route53/
    ├── Chart.yaml
    ├── values.yaml
    └── templates/
        ├── _helpers.tpl
        ├── configmap.yaml   # renders .Values.dns into records.yaml
        ├── cronjob.yaml     # mounts the ConfigMap at /config
        ├── serviceaccount.yaml
        └── secret.yaml      # optional, only when credentials are passed via values
```

## Runtime settings (environment variables)

Runtime behaviour is configured via environment variables (prefix `DDNS_`), set by the Helm chart.
The DNS records themselves are **not** env vars – they come from the config file.

| Variable                 | Description                                              | Default |
|--------------------------|----------------------------------------------------------|---------|
| `DDNS_CONFIG_FILE`       | Path to the records config file                          | `/config/records.yaml` |
| `DDNS_IPV4_LOOKUP_URL`   | Service returning the public IPv4 as plain text          | `https://checkip.amazonaws.com` |
| `DDNS_IPV6_LOOKUP_URL`   | Service returning the public IPv6 as plain text          | `https://api6.ipify.org` |
| `DDNS_DNS_TIMEOUT`       | Timeout in seconds per DNS query                         | `5` |
| `DDNS_DRY_RUN`           | Log intended changes without applying them               | `false` |
| `DDNS_LOG_LEVEL`         | Log level                                                | `INFO`  |

AWS credentials and region use the standard boto3 chain (`AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`,
`AWS_REGION`, or IRSA / pod identity via the service account). Never hard-code credentials, and never
log secrets.

Minimal IAM permissions required (scoped to the single hosted zone ARN where possible):
`route53:GetHostedZone`, `route53:ChangeResourceRecordSets`, and `route53:GetChange`.

The pod needs outbound DNS (UDP and TCP port 53) to the Route53 nameservers; mention this in the chart
docs for clusters with egress `NetworkPolicy`.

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

helm lint helm/dynamic-dns-route53
helm template ddns helm/dynamic-dns-route53 -f my-values.yaml
```

Deployment to clusters happens through the GitOps repo (Argo CD / Flux), not via `helm upgrade` by hand.

## Conventions

### Python
- Type hints everywhere; keep `ty` clean (`uv run ty check`).
- Keep modules small and pure where possible: config loading, IP lookup, DNS checking and Route53
  access are separate and injectable, so they can be tested independently.
- Use the standard `logging` module with a single, structured-friendly format; log one clear line per
  record: unchanged / created / updated / dry-run, including old and new values on a mismatch.
- Fail loudly: unexpected errors should propagate to the entrypoint, be logged, and produce a non-zero exit code.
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
  zone stay untouched.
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
  `image.repository/tag/pullPolicy`, `dryRun`, `logLevel`, `aws.region`, `aws.existingSecret`
  (or inline credentials rendered into a Secret), `serviceAccount.create/name/annotations` (for IRSA),
  `resources`, `nodeSelector`, `tolerations`, `affinity`.
- The chart's default `values.yaml` ships an example `dns` block; the real values live in the GitOps repo.
- Set `concurrencyPolicy: Forbid`, sensible `successfulJobsHistoryLimit` / `failedJobsHistoryLimit`,
  `backoffLimit`, and `activeDeadlineSeconds` so runs never pile up.
- Pod security: `runAsNonRoot: true`, `readOnlyRootFilesystem: true`, drop all capabilities,
  `allowPrivilegeEscalation: false`.
- Keep `Chart.yaml` `appVersion` in sync with the application version in `pyproject.toml`.
- Always run `helm lint` and `helm template` after changing the chart.
