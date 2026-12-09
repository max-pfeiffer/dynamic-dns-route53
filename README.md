# dynamic-dns-route53

Keeps the DNS records of **one domain** in **AWS Route53** up to date, running as a Kubernetes
CronJob:

- `A` / `AAAA` records always point at the **current public IP address** (dynamic DNS),
- `CNAME`, `MX`, `NS` and `SRV` records point at the hostnames from your configuration.

The records are declared in Helm values, so DNS changes go through pull requests in a GitOps
repository and are applied by Argo CD or Flux.

**Contents:** [How it works](#how-it-works) · [Configuration](#configuring-the-records) ·
[AWS setup](#aws-setup-iam-user-with-least-privilege) · [Installation](#installation) ·
[Runtime settings](#runtime-settings) · [Network](#network-requirements) ·
[Monitoring](#monitoring-and-logs) · [Troubleshooting](#troubleshooting) ·
[Local usage](#running-locally) · [Development](#development)

## How it works

Every run is a short one-shot Job with two strictly separated phases. Nothing is written to Route53
until every check of phase 1 has passed.

**Phase 1 – validate and plan (read-only):**

1. Validate the settings and the records config file; abort on any error.
2. Look up the current public IPv4 / IPv6 – only if `A` / `AAAA` records are configured.
3. Find the authoritative nameservers of the domain via DNS (an `NS` lookup) and check they belong
   to Route53.
4. Query every configured record **directly at those nameservers** and compare values and TTL with
   the desired state.
5. Everything matches: done. **No Route53 API call is made**, not even AWS credentials are used.
6. Something differs: verify the hosted zone with `GetHostedZone` – it must be public, belong to the
   configured domain and be served by the nameservers that were just queried.

**Phase 2 – apply:**

7. Apply all changes with **one** `ChangeResourceRecordSets` call (`UPSERT`, atomic: all or
   nothing).
8. Re-query every changed record on all nameservers until they serve the new values.

So a run makes **0** Route53 API calls when nothing changed and exactly **2** when records change.
The application only creates and updates the configured records: it **never deletes** records and
leaves all other records of the hosted zone alone. Removing an entry from the values leaves the
record in Route53; delete it manually if needed. Values of configured records that were changed
manually in Route53 are overwritten.

Any error fails the run with a clear log line and a non-zero exit code, so the Kubernetes Job fails
and your monitoring can alert on it. There is no partial success: e.g. if the IPv6 lookup fails,
the `A` records are not updated either.

## Configuring the records

The records are the `dns` block of the Helm values; the chart renders it unchanged into the config
file `/config/records.yaml`:

```yaml
dns:
  domain: example.com                  # the domain of the hosted zone
  hostedZoneId: Z0123456789ABCDEFGHIJ  # required
  defaultTtl: 300                      # optional, 60-86400, default 300
  records:
    # A / AAAA: always the current public IP, no values
    - name: example.com
      type: A
    - name: home.example.com
      type: A
      ttl: 60                          # optional, overrides defaultTtl
    - name: vpn.example.com
      type: AAAA
    - name: "*.home.example.com"       # wildcard
      type: A

    # CNAME: exactly one target, not at the apex, no other record with the same name
    - name: www.example.com
      type: CNAME
      values: ["home.example.com"]

    # MX
    - name: example.com
      type: MX
      values:
        - preference: 10
          host: mx1.example.net
        - preference: 20
          host: mx2.example.net

    # SRV: the name starts with _<service>._<protocol>
    - name: _sip._tcp.example.com
      type: SRV
      values:
        - priority: 10
          weight: 60
          port: 5060
          target: home.example.com

    # NS: delegates a subdomain (not allowed at the apex) ...
    - name: lab.example.com
      type: NS
      values: ["ns1.lab.example.com", "ns2.example.net"]
    # ... with a glue record for its in-bailiwick nameserver
    - name: ns1.lab.example.com
      type: A
```

| Type    | Value                             | Source                        |
|---------|-----------------------------------|-------------------------------|
| `A`     | IPv4 address                      | current public IPv4 (runtime) |
| `AAAA`  | IPv6 address                      | current public IPv6 (runtime) |
| `CNAME` | one hostname                      | `values`                      |
| `MX`    | `preference` + `host`             | `values`                      |
| `NS`    | nameserver hostnames              | `values`                      |
| `SRV`   | `priority`, `weight`, `port`, `target` | `values`                 |

Other record types (`TXT`, `CAA`, `PTR`, …), alias records and routing policies are not supported
and are rejected. Records of other types for the same names stay untouched.

**Validation.** Invalid values are rejected before anything is deployed – by the chart's
`values.schema.json` and template checks (`helm template`, Argo CD / Flux sync) – and again by the
application before it does anything. All problems are reported at once, each naming the record.
Among others:

- record names must be inside `domain`; names and types must be unique,
- `A`/`AAAA` records take no `values`, all other types require them,
- no `CNAME` at the apex, next to other records of the same name, or in a loop,
- no `NS` at the apex, no records below a delegation except its glue records,
- `MX` hosts and `SRV` targets must be hostnames (no IP addresses, no `CNAME`s),
- unknown keys are an error, so typos fail instead of being ignored.

## AWS setup: IAM user with least privilege

The application needs exactly two Route53 actions, both only on your hosted zone:

| Action                              | Used for                                                       |
|-------------------------------------|----------------------------------------------------------------|
| `route53:GetHostedZone`             | verify the zone before writing (public, domain, nameservers)  |
| `route53:ChangeResourceRecordSets`  | apply the changes, only `UPSERT`                               |

Both are only called when a record differs. No `ListHostedZones*`, `ListResourceRecordSets` or
`GetChange` permission is needed: the current state is read via DNS, and the change is verified via
DNS as well.

### The policy

`ChangeResourceRecordSets` is further restricted with Route53's
[condition keys](https://docs.aws.amazon.com/Route53/latest/DeveloperGuide/specifying-rrset-conditions.html),
so the user can only **upsert** exactly the **record names and types** of your configuration – it
can't delete records or touch any other record of the zone. Example for the records
`example.com` (A, MX), `home.example.com` (A), `*.home.example.com` (A) and `www.example.com`
(CNAME):

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "VerifyHostedZone",
      "Effect": "Allow",
      "Action": "route53:GetHostedZone",
      "Resource": "arn:aws:route53:::hostedzone/Z0123456789ABCDEFGHIJ"
    },
    {
      "Sid": "UpsertConfiguredRecords",
      "Effect": "Allow",
      "Action": "route53:ChangeResourceRecordSets",
      "Resource": "arn:aws:route53:::hostedzone/Z0123456789ABCDEFGHIJ",
      "Condition": {
        "ForAllValues:StringEquals": {
          "route53:ChangeResourceRecordSetsActions": ["UPSERT"],
          "route53:ChangeResourceRecordSetsRecordTypes": ["A", "CNAME", "MX"],
          "route53:ChangeResourceRecordSetsNormalizedRecordNames": [
            "example.com",
            "home.example.com",
            "\\052.home.example.com",
            "www.example.com"
          ]
        }
      }
    }
  ]
}
```

Adapt it to your configuration:

- Replace `Z0123456789ABCDEFGHIJ` with your hosted zone id (twice).
- `RecordTypes`: every type you use (`A`, `AAAA`, `CNAME`, `MX`, `NS`, `SRV`).
- `NormalizedRecordNames`: every record name, **lowercase and without trailing dot**. Characters
  other than `a-z`, `0-9`, `-`, `_` and `.` are written as backslash + three-digit octal code: the
  wildcard `*` becomes `\052`, which is `"\\052"` in JSON.
- The policy and the records have to be kept in sync. A record added to the values but not to the
  policy makes the run fail with `AccessDenied` – deliberately loud, so you notice. If you prefer
  less maintenance over the tightest scope, replace the names condition with a suffix match such as
  `"ForAllValues:StringLike": {"route53:ChangeResourceRecordSetsNormalizedRecordNames": ["*.example.com", "example.com"]}`
  (still upsert-only and limited to the zone).

### Create the user and the access key

With the AWS CLI (as an administrator), after saving the policy as `policy.json`:

```console
aws iam create-user --user-name dynamic-dns-route53
aws iam put-user-policy --user-name dynamic-dns-route53 \
  --policy-name route53-records --policy-document file://policy.json
aws iam create-access-key --user-name dynamic-dns-route53
```

The user gets no console password, no group and no other policy. `create-access-key` prints the
`AccessKeyId` and `SecretAccessKey` once – store them right away in your secret store and nowhere
else. Rotate the key regularly (create a second key, update the secret, delete the old key).

### Provide the credentials to the CronJob

Create a Kubernetes Secret with exactly the keys `AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY`,
ideally through your secret management (External Secrets Operator, SOPS, Sealed Secrets) so the key
never lands in git. Manually:

```console
kubectl -n dynamic-dns create secret generic route53-credentials \
  --from-literal=AWS_ACCESS_KEY_ID=AKIA... \
  --from-literal=AWS_SECRET_ACCESS_KEY=...
```

and reference it in the values:

```yaml
aws:
  existingSecret: route53-credentials
```

The chart never renders credentials itself. On EKS you can use **IRSA** or **EKS Pod Identity**
instead of a user: attach the same policy to a role and set `serviceAccount.annotations` (e.g.
`eks.amazonaws.com/role-arn`) and `aws.region`.

## Installation

The Helm chart is published as an OCI artifact on GHCR, the image as
`ghcr.io/max-pfeiffer/dynamic-dns-route53` (linux/amd64 and linux/arm64). Both are signed with
cosign.

```console
helm install ddns oci://ghcr.io/max-pfeiffer/charts/dynamic-dns-route53 \
  --version <version> --namespace dynamic-dns --create-namespace -f values.yaml
```

With Argo CD (`values.yaml` in your GitOps repository):

```yaml
apiVersion: argoproj.io/v1alpha1
kind: Application
metadata:
  name: dynamic-dns-route53
  namespace: argocd
spec:
  project: default
  source:
    repoURL: ghcr.io/max-pfeiffer/charts   # OCI, without oci:// prefix
    chart: dynamic-dns-route53
    targetRevision: <version>
    helm:
      valuesObject:
        schedule: "*/5 * * * *"
        aws:
          existingSecret: route53-credentials
        dns:
          domain: example.com
          hostedZoneId: Z0123456789ABCDEFGHIJ
          records:
            - name: home.example.com
              type: A
  destination:
    server: https://kubernetes.default.svc
    namespace: dynamic-dns
  syncPolicy:
    automated:
      prune: true
      selfHeal: true
    syncOptions:
      - CreateNamespace=true
```

Depending on your Argo CD version, `ghcr.io/max-pfeiffer/charts` has to be registered once as a Helm
repository with `enableOCI: "true"`.

The [chart README](https://github.com/max-pfeiffer/dynamic-dns-route53/blob/main/helm/dynamic-dns-route53/README.md)
lists all Helm values. The most important ones: `schedule`, `dns`, `aws.existingSecret`,
`dryRun`, `logLevel`, `job.*` and `resources`.

Verify the signature of an image:

```console
cosign verify ghcr.io/max-pfeiffer/dynamic-dns-route53:<version> \
  --certificate-identity-regexp '^https://github.com/max-pfeiffer/dynamic-dns-route53/' \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com
```

## Runtime settings

The chart sets these environment variables from its values; when running the image yourself, set
them directly. Unknown `DDNS_*` variables are an error (typo protection).

| Variable               | Helm value      | Description                                               | Default |
|------------------------|-----------------|-----------------------------------------------------------|---------|
| `DDNS_CONFIG_FILE`     | –               | Path to the records config file                           | `/config/records.yaml` |
| `DDNS_IPV4_LOOKUP_URL` | `ipv4LookupUrl` | HTTPS service returning the public IPv4 as plain text     | `https://checkip.amazonaws.com` |
| `DDNS_IPV6_LOOKUP_URL` | `ipv6LookupUrl` | HTTPS service returning the public IPv6 as plain text     | `https://api6.ipify.org` |
| `DDNS_DNS_TIMEOUT`     | `dnsTimeout`    | Seconds per DNS query                                     | `5` |
| `DDNS_HTTP_TIMEOUT`    | `httpTimeout`   | Seconds per public IP lookup, incl. retries               | `10` |
| `DDNS_CHANGE_TIMEOUT`  | `changeTimeout` | Max seconds until all nameservers serve a change          | `180` |
| `DDNS_DRY_RUN`         | `dryRun`        | Log the intended changes without applying them            | `false` |
| `DDNS_LOG_LEVEL`       | `logLevel`      | `DEBUG`, `INFO`, `WARNING`, `ERROR` or `CRITICAL`         | `INFO` |

AWS credentials and region come from the standard AWS SDK chain: `AWS_ACCESS_KEY_ID` /
`AWS_SECRET_ACCESS_KEY`, `AWS_REGION`, IRSA or pod identity.

The public IP is the address your cluster's outbound traffic comes from, so run the CronJob in the
network whose address you want to publish.

## Network requirements

With an egress `NetworkPolicy` / `CiliumNetworkPolicy`, allow the pods to reach:

- the cluster DNS (to find the nameservers of the domain),
- the Route53 nameservers `ns-*.awsdns-*` on port 53, **UDP and TCP**, over IPv4,
- HTTPS to the IP lookup services and to `route53.amazonaws.com` (and STS when using IRSA / pod
  identity).

## Monitoring and logs

The application logs one JSON object per line to stdout. The field names fit VictoriaLogs' vlagent
and similar collectors without extra configuration:

| Field     | Content                                                                       |
|-----------|-------------------------------------------------------------------------------|
| `msg`     | human-readable message                                                        |
| `time`    | RFC 3339 timestamp in UTC                                                     |
| `level`   | `debug`, `info`, `warning`, `error`, `critical`                               |
| `event`   | `record_unchanged`, `record_created`, `record_updated`, `record_dry_run`, `run_finished`, `run_failed`, … |
| context   | `record_name`, `record_type`, `old_values`, `new_values`, `ttl`, `change_id`, `route53_api_calls`, `error_type`, `error`, … |

Every run ends with exactly one `run_finished` line (with counts per action and the number of
Route53 API calls) or one `run_failed` line. A failed run exits non-zero; after `job.backoffLimit`
retries the Job fails – alert on that, e.g. with kube-state-metrics' `kube_job_failed` /
`kube_job_status_failed`. Example LogsQL query for VictoriaLogs:

```text
kubernetes.container_name:dynamic-dns-route53 event:in(record_created, record_updated, run_failed)
```

## Troubleshooting

| Error                                                   | Meaning and fix |
|---------------------------------------------------------|-----------------|
| `config file … is invalid`                              | The values break a rule; every problem is listed with the record it concerns. |
| `unknown environment variable(s): DDNS_…`               | A typo in a `DDNS_*` variable. |
| `IPv4 lookup at … failed` / `not a public address`      | The lookup service is unreachable or returned a private / CGNAT address. |
| `… is not delegated to Route53`                         | The domain's `NS` records point to other nameservers; check the delegation at your registrar. |
| `the name holds a CNAME …`                              | A manually created `CNAME` is in the way of a configured record; delete it in Route53. |
| `non-authoritative answer …`                            | The record lies below a subdomain delegated elsewhere. |
| `hosted zone … is for …, not for …` / `private zone` / `served by another hosted zone` | `hostedZoneId` doesn't match `domain` or the public delegation. |
| `AccessDenied`                                          | The IAM policy doesn't allow this record name or type – add it to the policy. |
| `InvalidChangeBatch: …`                                 | Route53 rejected the change, e.g. a `CNAME` next to existing records, or a record type change (`A` → `CNAME`): delete the old record manually. Nothing was changed. |
| `the change was not served by all nameservers within …` | Route53 took longer than `changeTimeout`; the change may still be applied (the change id is logged). |

Run with `dryRun: true` to see what would change without writing, and `logLevel: DEBUG` for every
DNS query.

## Running locally

With [uv](https://docs.astral.sh/uv/), against your real zone:

```console
uv sync
DDNS_CONFIG_FILE=records.yaml uv run python -m dynamic_dns_route53 --validate-only
DDNS_CONFIG_FILE=records.yaml DDNS_DRY_RUN=true AWS_PROFILE=ddns \
  uv run python -m dynamic_dns_route53
```

With Podman (`records.yaml` has the format of the `dns` block, without the `dns:` key; `.env`
holds `AWS_ACCESS_KEY_ID` / `AWS_SECRET_ACCESS_KEY` and must not be committed):

```console
podman run --rm -v "$PWD/records.yaml:/config/records.yaml:ro,Z" --env-file .env \
  ghcr.io/max-pfeiffer/dynamic-dns-route53:<version>
```

`--validate-only` needs neither network nor AWS credentials – useful in the CI of your GitOps
repository:

```console
yq '.dns' values.yaml > records.yaml
podman run --rm -v "$PWD/records.yaml:/config/records.yaml:ro,Z" \
  ghcr.io/max-pfeiffer/dynamic-dns-route53:<version> --validate-only
```

## Development

Requires [uv](https://docs.astral.sh/uv/), Podman and Helm.

```console
uv sync
uv run pre-commit install      # hooks: ruff, ty, helm lint, helm-docs, version sync, …
uv run pytest                  # unit and end-to-end tests (moto, no real AWS)
uv run pre-commit run --all-files
podman build -t dynamic-dns-route53:dev .
tests/helm/run.sh              # chart validation tests
```

CI (GitHub Actions) runs all pre-commit hooks, the tests, the chart tests with Helm 3 and 4 and an
image smoke test. Commit messages follow [Conventional Commits](https://www.conventionalcommits.org/);
release-please creates the release pull request, the version bump and the changelog, and merging it
publishes the image and the chart. See [CLAUDE.md](CLAUDE.md) for the detailed design.

## License

[MIT](LICENSE)
