# dynamic-dns-route53

Keeps the DNS records of one domain in AWS Route53 up to date, as a Kubernetes CronJob:

- `A` / `AAAA` records always point at the **current public IP** (dynamic DNS),
- `CNAME`, `MX`, `NS` and `SRV` records point at the hostnames from your config.

The records are declared in Helm values, so DNS changes go through pull requests in a GitOps
repository (Argo CD / Flux).

## How it works

Each run checks every record **via DNS**, directly at the zone's authoritative Route53
nameservers. Only if a record differs, it verifies the hosted zone and applies all changes in one
atomic Route53 call, then waits until every nameserver serves them.

- A run where nothing changed makes **no Route53 API call** at all.
- It only creates and updates the configured records; it never deletes records and leaves all
  other records of the hosted zone alone.
- Everything is validated first (Helm values schema, then the application); any error fails the
  Job, so failures show up in your cluster monitoring. Logs are JSON lines.

## Installation

The Helm chart is published as an OCI artifact on GHCR, the image as
`ghcr.io/max-pfeiffer/dynamic-dns-route53`. Both are signed with cosign (keyless).

```console
helm install ddns oci://ghcr.io/max-pfeiffer/charts/dynamic-dns-route53 -f values.yaml
```

```yaml
# values.yaml
dns:
  domain: example.com
  hostedZoneId: Z0123456789ABCDEFGHIJ
  records:
    - name: home.example.com
      type: A
    - name: www.example.com
      type: CNAME
      values: ["home.example.com"]
serviceAccount:
  annotations:
    eks.amazonaws.com/role-arn: arn:aws:iam::123456789012:role/dynamic-dns-route53
aws:
  region: eu-central-1
```

See the [chart README](https://github.com/max-pfeiffer/dynamic-dns-route53/blob/main/helm/dynamic-dns-route53/README.md)
for all record types, the values, the IAM policy and the network requirements.

Verify the signature of the image:

```console
cosign verify ghcr.io/max-pfeiffer/dynamic-dns-route53:<version> \
  --certificate-identity-regexp 'https://github.com/max-pfeiffer/dynamic-dns-route53/' \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com
```

## Development

Requires [uv](https://docs.astral.sh/uv/), Podman and Helm.

```console
uv sync
uv run pre-commit install
uv run pytest
uv run pre-commit run --all-files
DDNS_CONFIG_FILE=examples/records.yaml uv run python -m dynamic_dns_route53 --validate-only
podman build -t dynamic-dns-route53:dev .
tests/helm/run.sh
```

Commit messages follow [Conventional Commits](https://www.conventionalcommits.org/); releases,
versions and the changelog are created by release-please.

## License

[MIT](LICENSE)
