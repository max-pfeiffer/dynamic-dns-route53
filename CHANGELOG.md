# Changelog

## [0.2.0](https://github.com/max-pfeiffer/dynamic-dns-route53/compare/v0.1.2...v0.2.0) (2026-12-10)


### Features

* pin the image by digest, disable service links, budget retries ([a1c4e8d](https://github.com/max-pfeiffer/dynamic-dns-route53/commit/a1c4e8d575c3fa67a990ba92e3d760b464b2eee5))
* pin the image by digest, disable service links, budget retries ([c47bb13](https://github.com/max-pfeiffer/dynamic-dns-route53/commit/c47bb13903b1aea6a9cc75d1aa94737b2bf8fc7f))


### Bug Fixes

* bound DNS time per run, explain verification timeouts, log SIGTERM ([57bf239](https://github.com/max-pfeiffer/dynamic-dns-route53/commit/57bf239b8854c5b714a354daf784ca25ff050744))
* bound DNS time per run, explain verification timeouts, log SIGTERM ([a8b1db3](https://github.com/max-pfeiffer/dynamic-dns-route53/commit/a8b1db3d766169466b79adeb9c7e505a49454eb6))
* keep failure context in the logs, inject sleep into the IP lookup ([49b7950](https://github.com/max-pfeiffer/dynamic-dns-route53/commit/49b795076fd030c15da4214a3ebea853f5dc6c97))
* keep failure context in the logs, inject sleep into the IP lookup ([3e6f57f](https://github.com/max-pfeiffer/dynamic-dns-route53/commit/3e6f57f24243b0584908e090b0b68839a0613a69))
* reject wildcard NS records and nameservers named like their dele… ([7b58ae8](https://github.com/max-pfeiffer/dynamic-dns-route53/commit/7b58ae8027c1995ea0999b74fe35ff2d69e3491c))
* reject wildcard NS records and nameservers named like their delegation ([fafb20e](https://github.com/max-pfeiffer/dynamic-dns-route53/commit/fafb20e1ce60844f3bd98f9fc71ed7753e4621e4))


### Documentation

* GHCR packages are public without a manual step ([40ea1ae](https://github.com/max-pfeiffer/dynamic-dns-route53/commit/40ea1aea998d276e3832d3660cc03b197a6d4ddd))
* GHCR packages are public without a manual step ([0c83569](https://github.com/max-pfeiffer/dynamic-dns-route53/commit/0c83569d38d172736946e8b3e3a27dce98efc619))

## [0.1.2](https://github.com/max-pfeiffer/dynamic-dns-route53/compare/v0.1.1...v0.1.2) (2026-12-10)


### Bug Fixes

* install QEMU from qemu-user-binfmt for the arm64 image build ([39fbdcc](https://github.com/max-pfeiffer/dynamic-dns-route53/commit/39fbdcc0d09e00f3ece1d795ffb37b24c9081b49))
* install QEMU from qemu-user-binfmt for the arm64 image build ([a52e334](https://github.com/max-pfeiffer/dynamic-dns-route53/commit/a52e3344ed7fb1f12d33c4567c3f1d765dfdd1dd))

## [0.1.1](https://github.com/max-pfeiffer/dynamic-dns-route53/compare/v0.1.0...v0.1.1) (2026-12-10)


### Bug Fixes

* pin cosign-installer to a full version ([0a4667e](https://github.com/max-pfeiffer/dynamic-dns-route53/commit/0a4667eba4a3cd522f19a3e6351b669f91d963b1))
* pin cosign-installer to a full version ([f418450](https://github.com/max-pfeiffer/dynamic-dns-route53/commit/f41845038534b3492d2183e3a413af64f78cc54b))

## 0.1.0 (2026-12-10)


### ⚠ BREAKING CHANGES

* the values serviceAccount.* and aws.region are removed and aws.existingSecret is required.

### Features

* add container image built with Podman ([7d305b0](https://github.com/max-pfeiffer/dynamic-dns-route53/commit/7d305b0766c574850c29481bc09365f2e31a1f4d))
* add container image built with Podman ([681c4f9](https://github.com/max-pfeiffer/dynamic-dns-route53/commit/681c4f93b99c51eb0acf73b0c38fa97469c23e5c))
* add Helm chart deploying the CronJob ([39223c3](https://github.com/max-pfeiffer/dynamic-dns-route53/commit/39223c3586aa97bcd5ffe3fc2c7ee65e7a8b5732))
* add Helm chart deploying the CronJob ([dbd9619](https://github.com/max-pfeiffer/dynamic-dns-route53/commit/dbd961989c6d752d3c5cda2b66c05ade44d1ae88))
* added claude instructions ([339da59](https://github.com/max-pfeiffer/dynamic-dns-route53/commit/339da590540d7c12c6efc6e3f2314d3dcf515111))
* automate releases with release-please, publish image and chart … ([97df645](https://github.com/max-pfeiffer/dynamic-dns-route53/commit/97df6459ab51e66b4b3b38dabc830f7702f2779d))
* automate releases with release-please, publish image and chart to GHCR ([8841f6f](https://github.com/max-pfeiffer/dynamic-dns-route53/commit/8841f6f264b176fb0c8ae8a5577109444de80356))
* check records via DNS against the authoritative nameservers ([1d36980](https://github.com/max-pfeiffer/dynamic-dns-route53/commit/1d369801daaa204a5d58af4203f373ca996ffa4c))
* check records via DNS against the authoritative nameservers ([10fd5e6](https://github.com/max-pfeiffer/dynamic-dns-route53/commit/10fd5e6416b58a96d00318e0932a8a03af22bcfa))
* finalised claude instructions ([147b147](https://github.com/max-pfeiffer/dynamic-dns-route53/commit/147b147cd3d1d53177b38a8e2b11c2ec6eef7128))
* look up the current public IPv4 and IPv6 address ([15accba](https://github.com/max-pfeiffer/dynamic-dns-route53/commit/15accba53661b52bc9a8b6ab9931844299b905aa))
* release ([d3b8cd7](https://github.com/max-pfeiffer/dynamic-dns-route53/commit/d3b8cd751ed2659af646d9b805bda845f98b88ea))
* remove the ServiceAccount from the Helm chart ([944fef3](https://github.com/max-pfeiffer/dynamic-dns-route53/commit/944fef3bb6f26a55403abd06412cb1c0df490ed3))
* synchronise records with Route53 when the DNS check finds a dif… ([459a2be](https://github.com/max-pfeiffer/dynamic-dns-route53/commit/459a2be430de2a5134bc29367742738a9389d146))
* synchronise records with Route53 when the DNS check finds a difference ([9de4eca](https://github.com/max-pfeiffer/dynamic-dns-route53/commit/9de4ecaac97f60aa8f438f4200640606f3a1c94c))
* updated claude instructions ([d4c76bb](https://github.com/max-pfeiffer/dynamic-dns-route53/commit/d4c76bbd070bba8d6ad1d1585aacd6dd272c3890))
* validate settings and config file, add --validate-only mode ([601b91a](https://github.com/max-pfeiffer/dynamic-dns-route53/commit/601b91a21ed9b39c2aacac745ae3226952391ac3))


### Bug Fixes

* capture the expected failure in the invalid-config smoke test ([59b759b](https://github.com/max-pfeiffer/dynamic-dns-route53/commit/59b759b46cbac0132f1565edb51c68e43f5b9134))
* pin setup-uv to a full version ([2d6ebe8](https://github.com/max-pfeiffer/dynamic-dns-route53/commit/2d6ebe8fcc2cfa7470ce6a61f11bc5729cf07eae))
* put two spaces before inline comments in the chart YAML ([beea96e](https://github.com/max-pfeiffer/dynamic-dns-route53/commit/beea96eb9bb688115b9f088bebb660466ddb2384))


### Documentation

* document configuration, least-privilege IAM user, operation ([434a6a7](https://github.com/max-pfeiffer/dynamic-dns-route53/commit/434a6a7811f824fadb14649017e792afcbf37a82))
* scope the IAM policy to the hosted zone only ([582a792](https://github.com/max-pfeiffer/dynamic-dns-route53/commit/582a792611ee8530473fd7b375bb0134ecdde453))
