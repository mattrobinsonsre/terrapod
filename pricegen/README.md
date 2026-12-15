# pricegen — self-generated cloud pricing data (#893)

Terrapod's cost engine ([`services/terrapod/services/cost/`](../services/terrapod/services/cost/))
prices Terraform/OpenTofu resources against a pricesheet — a native, pure-Python
matcher/pricer that ships no binary and shells out to nothing.

`pricegen` **produces that pricesheet ourselves, directly from the official cloud
pricing APIs**, so Terrapod depends on no third-party hosted feed — and it covers
AWS, Azure, and GCP.

## Hard constraint

Pricing data comes **only** from first-class official cloud-provider pricing
APIs — AWS Price List Bulk API, Azure Retail Prices API, GCP Cloud Billing
Catalog. **No third-party pricing product, dataset, API, or code is in scope —
Infracost is excluded in every form (including its OSS pricing-api).** The
SKU→resource mapping is Terrapod's own original work (the recipe YAML).

## Architecture (provider-agnostic)

The three clouds' feeds are structurally unrelated, so a per-cloud **adapter**
normalizes each into one shape and a **shared engine** does everything else.
Adding a cloud = an adapter + recipes; the engine never changes.

```
pricegen/
  models.py              # Unit(family, attrs, prices[])  — the normalized shape
  engine.py              # recipes × Units → rows   (regex-capable, tier-aware)
  generate.py            # CLI: pick provider, run engine, inspect a recipe's rows
  providers/
    aws/   { adapter.py, defaults.yaml, recipes/*.yaml }
    azure/ { adapter.py, defaults.yaml, recipes/*.yaml }   # VM proven
    gcp/   { adapter.py, defaults.yaml, recipes/*.yaml }   # compute proven
```

- **Adapter** — normalizes the vendor feed into `Unit`s. AWS joins `products`+`terms`;
  Azure iterates its flat `Items[]`; GCP expands `skus`→`tieredRates`.
- **`defaults.yaml`** (per provider) — the shared "pick the canonical SKU variant"
  knowledge (AWS: `OnDemand`/`Shared`/`Used`/`NA`/`No-License`), the pricing
  dimensions on every row, and the default price term. Applied to a unit only
  where it *has* that attribute, so a resource lacking a dimension skips it.
- **Recipe** (per resource type) — thin. A resource is a list of **components**
  (a cloud resource often has several priced parts — an instance + its storage +
  its IOPS). Each component maps one product family (by **regex**) to one row
  shape: the `match` attributes → `match_set`, the `service_class`, the charge
  `type`, and the `tier` mode.

### Hard-won mechanisms

- **Regex field resolution.** The value we need often lives *inside a string*:
  Azure's OS/tier in `productName`/`skuName`, GCP's machine family in the sku
  `description`. So `match`/`pricing`/`select` support `{attr: X, regex: '(cap)'}`
  extraction and `{regex: 'pat', negate: bool}` filters, not just direct lookup.
- **The exceptions layer (`tier_bounds`).** Some pricing facts aren't structured
  in the vendor API — EBS io2's 32000/64000 tier breaks and gp3's free
  3000-IOPS baseline are *domain knowledge* every SKU reports as `0-Inf`. These
  live in a small, stable per-resource `tier_bounds` table — exactly the
  "exceptions layered on the pattern" model.
- **Obeying the throttle the server states, not a local ladder.** Azure's retail
  prices endpoint allows roughly ten requests per window and asks for a 60s wait
  when it refuses (`x-ms-ratelimit-retailprices-retry-after`), while a full
  `Virtual Machines` walk needs 130+ paged requests. So the bounded retry waits
  as long as the response asked for, capped; the local 3/6/12s ladder is only
  the fallback for a server that refuses without saying how long. Before this
  the ladder totalled 21s inside a 60s window, so the azure shard failed
  outright on 2026-12-15 and blocked the weekly publish (#2808). Two traps worth
  not rediscovering: **`$top` on that API is a TOTAL cap rather than a page
  size** — the default page size is already the maximum 1000, and passing
  `$top=1000` returns a `NextPageLink` carrying `$top=0`, which truncates the
  walk while looking like a clean run — and **the budget it advertises alongside
  the wait does not decrement** (measured at a constant 9 across 14 consecutive
  live requests), so nothing can pace on it.

## Coverage & accuracy

- **`aws_instance`: 1362 rows** for `us-east-1`, carrying the newest instance
  families at current rates.
- **`aws_ebs_volume` (composite: storage + IOPS)** prices every tier, including
  io2's storage + base-IOPS tier.

Bottom line: **prices/rates come straight from the official cloud APIs; the
mapping is thin recipes; a small, stable exceptions layer covers the tier facts
the API doesn't structure.** Azure is a direct map + regex extraction; GCP is
**computed** (an instance = Σ vCPU-core + RAM-GB skus × a machine-type catalog)
and needs a free read-only API key.

### Not a pricegen concern: derived-cost resources

Resources whose cost is *inferred from other resources* — autoscaling groups,
EKS node groups, Fargate services, spot fleets — get **no sheet row**. Deriving
their cost (ASG → launch template → instance_type × capacity) is an **engine**
job over the plan's resource graph, layered on the unit prices this generates.
Today they land in the `unpriced` bucket the AI-estimate layer (#871) already
covers; a future deterministic resolver is a `services/…/cost` enhancement.

## Running it

Requires `pyyaml` (and `ijson` for the large AmazonEC2 offer). Offer files are
large (one EC2 region ≈ 458 MB) — cached under `.cache/` (gitignored). The
fetcher **stream-filters** big offers with ijson to just the families a recipe
needs, so RAM stays flat (~50 MB) regardless of offer size instead of the
~2.5 GB a whole-file `json.load` would take; the full 9-recipe publish peaks
around 270 MB. Recipes whose `fetch:` block has a `families` key take the
streaming path; the shared EC2 download is cached across recipes in one run.

```sh
# fetch one AWS region offer (public, no credentials)
curl -s "https://pricing.us-east-1.amazonaws.com$(curl -s \
  https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AmazonEC2/current/region_index.json \
  | python3 -c "import sys,json;print(json.load(sys.stdin)['regions']['us-east-1']['currentVersionUrl'])")" \
  -o pricegen/.cache/ec2-us-east-1.json

# generate + inspect one recipe's rows + drift diagnostics (from the repo root)
python3 -m pricegen.generate --provider aws --recipe aws_instance \
  --offer pricegen/.cache/ec2-us-east-1.json

# write a sheet (CSV for dev inspection; gzipped YAML is the published format)
python3 -m pricegen.generate --provider aws --recipe aws_ebs_volume \
  --offer pricegen/.cache/ec2-us-east-1.json --out /tmp/ebs.csv
```

### Multi-region (#1025)

The published sheet covers **every** region. Nothing on the generate or consumer
side is region-specific: an AWS row's region comes from its product `regionCode`,
an Azure row's from `armRegionName`, GCP direct rows carry every `serviceRegion`,
and the consumer resolves each resource's region per-resource (#871) — so a plan
spanning regions is priced correctly. Region is purely a **fetch** concern.

Because the AmazonEC2 offer is ≈458 MB *per region*, doing all regions on one
runner is disk-/bandwidth-bound, so the weekly CI job (`pricesheet.yml`) **fans
out** — the work is split into shards, each fetching only its slice at flat
RAM/disk and emitting a *partial* sheet, then a `merge` job combines them:

| Shard | Flags | Covers |
|---|---|---|
| `aws-<region>` (one per region, discovered live from the EC2 region index) | `--only aws --region <r>` | that region's regional AWS recipes |
| `aws-global` | `--only aws --global-only` | Route53 + CloudFront (global offers, generated once) |
| `azure` | `--only azure --all-regions` | all Azure regions (one paginated pass, filter dropped) |
| `gcp` | `--only gcp` | all GCP regions (its catalog is already all-region) |

`pricegen.shard` is the single source both `fetch_offers` and `publish` use to
decide which recipes + regions a shard covers, so a shard can never generate a
recipe whose offer it didn't fetch. `pricegen.merge` then concatenates the
partial sheets' products and aggregates the per-recipe drift manifests.

```sh
# one shard (what a CI matrix leg runs): fetch its slice, emit a partial
python3 -m pricegen.fetch_offers --only aws --region us-west-2
python3 -m pricegen.publish --only aws --region us-west-2 \
  --out partial-aws-us-west-2.prices.yaml.gz --manifest partial-aws-us-west-2.manifest.json

# merge every shard's partials into the published sheet
python3 -m pricegen.merge --sheets 'partial-*.prices.yaml.gz' \
  --manifests 'partial-*.manifest.json' --out prices.yaml.gz --manifest manifest.json
```

With **no** flags, `fetch_offers`/`publish` process every recipe across the
`regions:` set in `recipes.yaml` (a curated set so a local single-runner pass
stays quick) in one go — the local-dev default. The standalone `generate` CLI
above still runs one offer at a time (for inspection).

## Output + publishing

CSV is a dev-inspection format. The **published** format is
gzipped, normalized YAML (`prices.yaml.gz`), produced by a scheduled CI generator
and pushed to a **rolling GitHub Release** (asset clobbered each run) — the same
GitHub-hosted, no-extra-infra story as the container images and Helm chart.
`cost_estimation.prices_url` then defaults to that stable URL; air-gapped
operators mirror it as today. Weekly regeneration is the target cadence.

## Status

- [x] Provider-agnostic architecture (adapter → Unit → shared engine)
- [x] AWS adapter + `aws_instance` (parity) + `aws_ebs_volume` (composite, exceptions)
- [x] AWS RDS (`aws_db_instance`): instance + storage + io1/io2 provisioned IOPS, all validated end-to-end; Aurora (`aws_rds_cluster_instance`) instance hours (standard mode, 90 classes)
- [x] End-to-end pricing validation (real consumer engine, not just row-parity) + generator drift diagnostics
- [x] Azure adapter + `azurerm_linux_virtual_machine`, `azurerm_windows_virtual_machine` (Windows meter), `azurerm_public_ip`, `azurerm_kubernetes_cluster` (AKS Standard tier), `azurerm_storage_account` (replication-matched, volume-tiered), `azurerm_managed_disk` (fixed-price per size tier) — validated end-to-end. Azure adapter now bounds tiered meters (each tier ends at the next tier's start, not Inf)
- [x] GCP computed engine + `google_compute_instance` (Σ vCPU-core + GiB-RAM, formulaic catalog, zone→region); `google_compute_disk` (pd-standard/balanced/ssd, per-GiB), `google_compute_address` (static IP hourly), `google_storage_bucket` (Standard regional, band), `google_container_cluster` (GKE $0.10/hr mgmt fee) — validated end-to-end. GCP adapter skips leading $0 tiers; region resolution is case-insensitive (a bucket's uppercase `location`)
- [x] Publish pipeline: `fetch_offers` (official APIs) → `publish` (combined gzipped-YAML sheet + drift manifest) → `drift` guardrail → scheduled workflow to a rolling GitHub Release
- [x] Consumer reads the Terrapod YAML sheet (flip of `cost_estimation.prices_url` default deferred until coverage parity)
- [x] AWS breadth: `aws_sqs_queue`, `aws_lambda_function`, `aws_s3_bucket`, `aws_dynamodb_table`, `aws_nat_gateway`, `aws_eip`, `aws_lb` (ALB+NLB), `aws_elb`, `aws_ebs_snapshot`, `aws_efs_file_system`, `aws_kms_key` ($1 flat), `aws_secretsmanager_secret` ($0.40 flat), `aws_sns_topic` (publishes band), `aws_kinesis_stream` (shards × count), `aws_elasticache_cluster` (nodes × count), `aws_api_gateway_rest_api` + `aws_apigatewayv2_api` (tiered request bands) (deterministic + usage-driven, with low/typical/high cost bands)
- [x] Count-multiply engine feature (a component's cost × a resource attribute) + `aws_elasticache_cluster` (per-node × num_cache_nodes, by node_type + engine)
- [x] Multi-region (#1025): the published sheet covers **every** region, generated by a CI **fan-out** — one shard per AWS region (discovered live from the EC2 region index) + AWS-global + Azure (all regions, one pass) + GCP (native all-region), each emitting a partial sheet that `pricegen.merge` combines. Generate/consumer are unchanged: each row carries its region (AWS `regionCode`, Azure `armRegionName`, GCP `serviceRegions`) and the consumer resolves region per-resource (#871). `pricegen.shard` keeps `fetch_offers`+`publish` selecting the same slice. Sharding is what keeps each runner flat (the AmazonEC2 offer is ≈458 MB per region)
- [ ] More AWS breadth (CloudWatch, Redshift, MSK, OpenSearch) + an end-to-end pricing CI gate across regions
- [x] Cloud SQL (`google_sql_database_instance`): db-custom-N-M COMPUTED (vCPU + RAM parsed from the tier) + storage (Zonal PostgreSQL/MySQL)
- [x] Azure `azurerm_postgresql_flexible_server` (COMPUTED per vCore, tier derived from sku_name via resource_derivations)
- [ ] Azure `azurerm_mssql_database` (same pattern); Regional-HA + predefined Cloud SQL tiers
