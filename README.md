# PFAS Import

A batch pipeline that turns the [PFAS Data Hub](https://pdh.cnrs.fr) export into a curated feature table for
machine learning. Once a month it streams the source file into a data lake (Google Cloud Storage), derives
features for every PFAS measurement in mainland France from the distance to nearby PFAS sources, publishes
them to BigQuery and checks the result. The same code runs locally against SeaweedFS and PostgreSQL.

- **Quick start**: [`make setup`](#quick-start), then run the Kestra flow `pfas-trace.import`.
- **Check the result**: [Verify the result](#verify-the-result), the [verification queries](#verification-queries) and
  [screenshots of a cloud run](#evidence-from-a-cloud-run).
- **Architecture**: [final diagram and its evolution from v0.1](#architecture).

| Contents                                                                                                                         |
|----------------------------------------------------------------------------------------------------------------------------------|
| [Use case](#use-case) · [Team](#team) · [Data source](#data-source) · [Architecture](#architecture)                              |
| [Setup](#setup) · [Pipeline](#pipeline): [ingestion](#ingestion), [transformations](#transformations), [data model](#data-model), [partitioning and clustering](#partitioning-and-clustering), [orchestration](#orchestration) |
| [Verify the result](#verify-the-result) · [Evidence](#evidence-from-a-cloud-run) · [Known limitations](#known-limitations) · [Development](#development) |

# Use case

**Problem.** PFAS ("forever chemicals") are measured in water, soil and organisms all over Europe, but a single
measurement says little about where the contamination comes from. We want to learn how strongly PFAS
concentrations are linked to the industries around a measurement location.

**User.** The data science project `pfas_trace` (our module project in data science). It trains a regression
model that predicts the PFAS concentration of a measurement (`pfas_sum`) from the PFAS sources around its
location: production sites, known PFAS users and presumptive sources such as airports, military sites and
industrial sectors.

**Data product.** Two BigQuery tables, published monthly, that the model reads without further preparation:

- `pfas_features`: one row per measurement, with the label `pfas_sum` and the proximity features (distance to
  the nearest source and number of sources in distance bands, per source group);
- `pfas_facility_tokens`: the 32 nearest facilities of every measurement location (distance and direction), for
  a model that looks at the individual facilities instead of aggregates.

Every transformation below exists to produce these features; see [Transformations](#transformations).

# Team

| Member        | Contribution                                                                                               |
|---------------|------------------------------------------------------------------------------------------------------------|
| Björn Pfoster | Architecture v0.1, Docker setup, Kestra orchestration, the pipeline steps and storage adapters, Terraform and GCP, verification, documentation; everything after week 6 |
| Boris Lauper  | First download and feature extraction code (France filter, proximity features), docstrings, architecture v0.2; until week 6 |

Boris Lauper left the module in week 6/7 (his last commit is from 21 October 2026). Since then Björn Pfoster has
worked on the project alone, without further help. The git history reflects this.

# Data source

| Aspect              | Details                                                                                                                           |
|---------------------|-----------------------------------------------------------------------------------------------------------------------------------|
| Provenance          | [PFAS Data Hub](https://pdh.cnrs.fr) (CNRS). It merges PFAS measurements and source locations from 118 datasets (`dataset_id`, `dataset_name`, `source_url` name the original dataset of every row). |
| Access              | HTTPS download of the full export, no login: `https://pdh.cnrs.fr/download/full.parquet` (`DATASET_URL`). |
| Format              | One Parquet file, 21 columns, mostly strings; `date` is a string, `year` a float.                                                |
| Update frequency    | A new full export about once a month. There is no API for changes, no `updated_at` and no history: only the current snapshot. |
| Volume              | 254 MB, 1,332,987 rows (download of 2026-11-27); 1,101,600 rows in France.                                                        |

**Schema.** One row is either a measurement or a PFAS source, told apart by `category`:

| `category`                 | Rows      | in France | Meaning                                                                  |
|----------------------------|-----------|-----------|--------------------------------------------------------------------------|
| `Measurement`              | 1,320,345 | 1,100,062 | one analysis: `pfas_sum`, `unit`, `matrix` (medium), `date`, place       |
| `Presumptive`              | 12,391    | 1,506     | presumptive source, e.g. airport, military site; `sector` or `type`      |
| `Known PFAS user`          | 231       | 27        | industrial site known to use PFAS                                        |
| `PFAS production facility` | 20        | 5         | site producing PFAS                                                      |

Other columns: `lat`, `lon`, `name`, `city`, `country`, `type`, `sector`, `source_type`, `data_collection_method`,
`dataset_id`, `dataset_name`, `source_url`, `source_text`, `details` and `pfas_values` (per-compound values as text).

**Data quality risks** (and how the pipeline handles them):

| Risk                                                                                     | Handling                                                                 |
|------------------------------------------------------------------------------------------|--------------------------------------------------------------------------|
| 27 % of the measurements have no coordinates; 0.8 % no date (9 dates don't parse)        | dropped: no distance without a place, no time analysis without a date; dates that don't parse are logged as a warning ([Transformations](#transformations)) |
| Coordinates outside mainland France (overseas departments, broken records)              | mainland France bounding box filter; verify checks every row             |
| Mixed units: `ng/l` for water, `ng/kg dw`, `ng/kg fw`, `ng/kg` for solids               | kept as a column; models must not mix them; verify warns on unknown units |
| 71 % of the measurements have `pfas_sum = 0` (nothing detected)                          | kept: a real result and part of the label distribution                   |
| No measurement id; 28,334 rows equal in every column except `pfas_sum` (separate analyses at the same place and date) | kept; verify reports it as a warning                 |
| `city` empty for 36 % of the measurements; `sector` only set for sources                 | nullable columns; tier-2 groups fall back from `sector` to `type`       |
| Large free-text columns (`details`, `pfas_values`, `source_text`)                        | not read: they took ~3 GB RAM and are not needed for the use case        |
| The export may change its schema or content without notice                              | verify fails the run on missing columns or broken values                 |

# Architecture

![Architecture final](docs/architecture/architecture-final.png)

Source: [`docs/architecture/architecture-final.drawio`](docs/architecture/architecture-final.drawio). Earlier versions:
[v0.1](docs/architecture/architecture-v0.1.png) (week 3), [v0.2](docs/architecture/architecture-v0.2.png) (week 7).

**Where it runs.** Production runs on the server atc.darker.dev, self-hosted by Björn Pfoster: Kestra 2.0 with
`TARGET=cloud` on the GCP project `pfas-trace`. A sync flow on the server pulls the flows of this repository every
15 minutes (or when started by hand) into its own namespace. The steps run in the image
`ghcr.io/d4rkmindz/hslu-pfas-import:latest`, which GitHub Actions builds after CI passes on `main`
(`.github/workflows/publish-image.yml`); the server pulls it before every step (`PULL_POLICY=ALWAYS`). The local
docker compose stack (Kestra 1.1, [Setup](#setup)) is for development: the same flows with the locally built image.

Kestra starts every step as a container. With `TARGET=cloud` the download is streamed from the source straight into
Cloud Storage, never stored on the Kestra host. `transform` and `load` read their input from Cloud Storage into the
step container's memory; `load` sends the tables to BigQuery as load jobs (the BigQuery client writes each table to a
temporary Parquet file in the container for the upload). `TARGET=local` runs the same steps against SeaweedFS and
PostgreSQL (development, midterm).

**Evolution from v0.1**

| Topic             | v0.1 (week 3)                         | v0.2 (week 7)                      | Final                                                             | Why                                                                                                         |
|-------------------|---------------------------------------|------------------------------------|-------------------------------------------------------------------|-------------------------------------------------------------------------------------------------------------|
| Orchestrator      | "tool tbd"                            | Kestra                             | Kestra 2.0 on the server atc.darker.dev; docker compose for development; flow `import` with the subflow `step` | [ADR 0001](docs/adr/0001-orchestrator.md); one task definition for all four steps                           |
| Schedule          | weekly                                | monthly                            | monthly, missed runs: once                                        | the source publishes about monthly; a weekly run would only find the same file                              |
| Local object store| MinIO                                 | SeaweedFS                          | SeaweedFS                                                         | S3-compatible and runs in one container (`weed mini`)                                                       |
| Pipeline code     | one ingestion job                     | one job: download, extract, load   | four steps: extract, transform, load, verify                      | each step can be retried and rerun on its own, and its outputs are visible in Kestra                        |
| Local/cloud       | separate dev and prod paths           | separate paths                     | one code base, `TARGET=local` or `cloud`                          | GCS is used through its S3 API, so the object store code is the same                                        |
| Warehouse model   | staging → core → marts, star schema   | same                               | feature table + facility token table (+ ingestion state)          | the only consumer is an ML model that needs one wide row per sample; see [Data model](#data-model)          |
| Data quality      | "quality checks"                      | "quality checks"                   | `verify`: reconciliation with the import files + value rules      | checks are independent of the transform code, so a transform bug can't hide itself                          |
| Change detection  | checksum                              | checksum                           | SHA-256 of the raw file; transform and load skipped if unchanged  | no work and no new table version when the source didn't change                                              |
| Warehouse layout  | –                                     | –                                  | partitioning and clustering                                       | [Partitioning and clustering](#partitioning-and-clustering)                                                 |
| Raw history       | "raw snapshots"                       | "raw snapshots"                    | versioned buckets, last 12 versions                               | the source keeps no history; versioning keeps it without changing the pipeline's file names                |
| Credentials       | env / secret store                    | env / secret store                 | service account keys via `make setup` → Kestra secrets            | never in git or in the Terraform state                                                                      |

# Setup

## Prerequisites

- [Docker](https://docs.docker.com/get-docker/) with Docker Compose, and [make](https://www.gnu.org/software/make/).
  Give Docker at least 4 GB of memory: a pipeline step may use up to 2 GB (the transform peaks at about 1.5 GB).
- `TARGET=cloud` only: the [gcloud CLI](https://cloud.google.com/sdk/docs/install),
  [Terraform](https://developer.hashicorp.com/terraform/install) >= 1.7 and a Google account with a billing account.
  By list prices this costs well under 1 USD per month: 0.7 GB in BigQuery, up to ~3.5 GB of versioned files in
  Cloud Storage, and the transfer of the files to the local Kestra.
- macOS or Linux. On Windows, use [WSL2](https://learn.microsoft.com/windows/wsl/install).
- [uv](https://docs.astral.sh/uv/) is only needed to run the pipeline or the tests outside Docker (Development).

## Quick start

```bash
make setup
```

The first run copies `.env.example` to `.env` and `.env.docker.example` to `.env.docker`, then stops and lists the
`<placeholders>` to replace (passwords of your choice; `KESTRA_UI_PASSWORD` needs 8 characters with an uppercase
letter and a number). Set `TARGET=cloud` in `.env` for the cloud pipeline. Run `make setup` again afterwards. It

1. with `TARGET=cloud`: provisions Google Cloud, see [Cloud](#cloud-targetcloud),
2. builds the pipeline image and starts the containers (the Kestra image is ~2.8 GB on the first run),
3. writes the flow's settings into Kestra (see [Orchestrator](#orchestrator)).

`make setup` is safe to run again, e.g. after changing a value in `.env`. Then open Kestra on
[localhost:8080](http://localhost:8080) (login: `KESTRA_UI_USER`/`KESTRA_UI_PASSWORD`), flow `import` in the namespace
`pfas-trace`, and click "Execute" (see [Orchestration](#orchestration)). A run took about 6 minutes on the local stack, most of it the download
(about 4 minutes if the source is unchanged: transform and load are skipped); then [verify the result](#verify-the-result).

## Local or cloud: `TARGET`

`TARGET` in `.env` decides where the whole pipeline runs against:

| `TARGET`          | Raw and feature files (`raw`, `import`)                       | Features and ingestion state        |
|-------------------|---------------------------------------------------------------|-------------------------------------|
| `local` (default) | SeaweedFS buckets `S3_RAW_BUCKET`, `S3_IMPORT_BUCKET`         | PostgreSQL                          |
| `cloud`           | GCS buckets `<GCP_PROJECT_ID>-raw`, `<GCP_PROJECT_ID>-import` | BigQuery dataset `BIGQUERY_DATASET` |

Both use the same code: the GCS buckets are reached through GCS's S3-compatible API, like SeaweedFS. In the cloud,
the download is never stored locally: it is streamed into the raw bucket, and `transform` reads from it. Kestra and
the step containers run on the Kestra host: your machine with this setup, the server atc.darker.dev in production
([Architecture](#architecture)). To switch, change `TARGET` and run `make setup` again.

## Cloud (`TARGET=cloud`)

With `TARGET=cloud`, `make setup` provisions everything before it starts the containers:

1. logs you in to gcloud and to the Application Default Credentials for Terraform, if needed (opens the browser),
2. uses the project `GCP_PROJECT_ID`, or, if it is empty, creates the project `pfas-import-<random>` and writes its
   id to `.env`,
3. links a billing account if the project has none: `GCP_BILLING_ACCOUNT`, or your only open billing account,
4. runs Terraform (`make tf-init`, `make tf-apply`; you confirm the plan with `yes`), see [Terraform](#terraform),
5. creates a key of the pipeline's service account in `secrets/gcp-service-account.json` (for BigQuery) and an HMAC
   key for the buckets (`GCS_HMAC_*` in `.env`). Existing keys are reused while they are valid.

Your Google account needs to be allowed to create projects (or own `GCP_PROJECT_ID`), link a billing account,
enable APIs, create service accounts and their keys, and grant roles. The project owner role covers everything in an
existing project.

### Credentials

The secrets never enter git (`.env`, `.env.kestra` and `secrets/` are ignored) or the Terraform state (the keys are
created with gcloud). Kestra gets the passwords and keys as Kestra secrets (`SECRET_PFAS_*` in `.env.kestra`, which
`make up` writes from `.env`); the flow writes the service account key into each task's working directory only.

The service account `pfas-import-pipeline` gets only what the pipeline needs: `roles/storage.objectAdmin` on the two
data buckets, `roles/bigquery.dataEditor` on the dataset and `roles/bigquery.jobUser` on the project (jobs are
project resources).

If your organisation blocks service account keys (`constraints/iam.disableServiceAccountKeyCreation`), use your own
login for BigQuery instead and run `make setup` again:

```bash
mkdir -p secrets
cp ~/.config/gcloud/application_default_credentials.json secrets/gcp-service-account.json
```

### Terraform

[Terraform](https://developer.hashicorp.com/terraform/install) provisions the Google Cloud resources (`infra/`): the
APIs, the buckets `<GCP_PROJECT_ID>-raw` and `<GCP_PROJECT_ID>-import` (versioned, the last 12 versions of every file
are kept), the BigQuery dataset and the service account `pfas-import-pipeline` with its roles. Its state is in the
bucket `<GCP_PROJECT_ID>-tfstate`, which `make tf-init` creates if it doesn't exist. The `make tf-*` targets read
`GCP_PROJECT_ID`, `BIGQUERY_LOCATION` and `BIGQUERY_DATASET` from `.env`.

```shell
make tf-init
make tf-plan
make tf-apply
```

The tables belong to the pipeline, not to Terraform: `load` creates them with their partitioning and clustering
([Partitioning and clustering](#partitioning-and-clustering)).

`make tf-destroy` deletes the buckets with their files, the dataset with its tables and the service account with its
keys. It asks twice: for the project id, then Terraform's own `yes`. The project and the state bucket stay; to delete
the project, too: `gcloud projects delete <GCP_PROJECT_ID>`.

## Infrastructure

The containers are managed with [docker compose](https://docs.docker.com/desktop/):

```bash
make up    # start (also writes .env.kestra)
make down  # stop, the data stays
make stop  # stop and remove everything, including the data
```

All ports are published on `127.0.0.1` only.

### Database

This project uses PostgreSQL (with PostGIS) for `TARGET=local`. The database is set up automatically.

The database can be easily managed using [pgAdmin](https://www.pgadmin.org/) in development, available on [localhost:8086](http://localhost:8086).
Connecting to the PostgreSQL server requires you setting the password (`POSTGRES_PASSWORD` in `/.env`) once (click "Save Password").

### Object Storage

This project uses [SeaweedFS](https://github.com/seaweedfs/seaweedfs) for object storage with `TARGET=local`.

The following backends are made available:

- [Filer UI](http://localhost:8888/)
- [Master UI](http://localhost:9333)
- [Admin UI](http://localhost:23646)

### Orchestrator

This project uses [Kestra](https://kestra.io/) as workflow orchestrator. The reasoning for it is documented in
[`docs/adr/0001-orchestrator.md`](docs/adr/0001-orchestrator.md).

Kestra provides a management UI on [localhost:8080](http://localhost:8080). The registration is done by setting the .env variables
`KESTRA_UI_USER` and `KESTRA_UI_PASSWORD`.

#### Flows and their configuration

Two flows in the namespace `pfas-trace` (`docker/kestra/files/flows/`): `import` runs the steps `extract`,
`transform`, `load` and `verify`, each as a run of the flow `step`, which holds the task settings once.

`step` reads its settings from the [KV store](https://kestra.io/docs/concepts/kv-store) of its namespace
(`kv('TARGET')`, `kv('POSTGRES_HOST')`, ...), and passwords and keys from Kestra secrets (`secret('PFAS_...')`).
`make setup` writes the KV store from `.env`/`.env.docker` (see `scripts/setup.sh`, step `kv`), `make up` the secrets.
So the same flows run unchanged on the server atc.darker.dev, which has its own KV store and secrets in its own
namespace (there, `IMAGE` and `PULL_POLICY=ALWAYS` select the published image). The values are in the
Kestra UI under Namespaces > `pfas-trace` > KV Store.

# Pipeline

## Ingestion

`pfas_import extract` streams `full.parquet` over HTTPS into `raw/last_download.parquet` in 8 MiB chunks and
computes its SHA-256 on the way. Nothing is written to the local disk, so the production path depends on no local
storage. The file is replaced only once the download is complete: it is a multipart upload that is aborted on an
error, so a broken download leaves the previous file as it was. It then compares the hash with `pfas_ingestion_state.source_sha256`, the hash of the raw file that `load`
published last.

**Full, not incremental.** The source only offers its complete current snapshot: no change API, no `updated_at`, no
history. Incremental loading would first need a diff of two full files, which costs more than loading one. The
outputs need a full recompute anyway: a new or removed source facility changes the distance features of every
measurement around it, so even "unchanged" measurement rows can get new feature values. At 254 MB per month a full
load is cheap. Change detection keeps it from doing needless work: if the hash is unchanged, `transform` and `load`
are skipped.

**Monthly.** The hub publishes a new export about once a month, and the model is retrained at most that often. A more
frequent run would download the same file and stop after `extract`.

**Failure behaviour.**

| Failure                                    | What happens                                                                                                  |
|--------------------------------------------|---------------------------------------------------------------------------------------------------------------|
| Source unreachable, HTTP error, broken stream | the partial upload is discarded, the previous raw file stays; Kestra retries (3 attempts, exponential backoff); then the run fails red. Published tables stay unchanged. |
| `transform` fails                          | the import files are only written at the end, and like the raw file only replaced once written completely, so the previous ones stay; retried like extract |
| `load` fails                               | each table load is atomic (`WRITE_TRUNCATE`; PostgreSQL: one transaction for all three tables); the state is saved last, so the next run publishes again. See [Known limitations](#known-limitations) for BigQuery. |
| `verify` finds an error                    | the run fails red; nothing is rolled back, the data stays for investigation                                  |

## Transformations

`pfas_import transform` reads the raw file from the data lake and writes two Parquet files to the import bucket
(`domain/features.py`). Each step and why the use case needs it:

| # | Step                                     | Why                                                                                                                                           |
|---|------------------------------------------|-----------------------------------------------------------------------------------------------------------------------------------------------|
| 1 | Read 13 of 21 columns, in batches of 100,000 rows, keeping only mainland France | the free-text columns took ~3 GB RAM and got the task killed; the model doesn't use them. Peak memory is now about 1.5 GB |
| 2 | Mainland France with Corsica: `country = 'France'` and lat 41.3..51.1, lon -5.2..9.6 | 83 % of all measurements are in France, and `pfas_trace` models France. In the overseas departments the nearest source would be in mainland France, thousands of km away, which says nothing |
| 3 | Drop measurements without `lat`, `lon` or a `date` that parses | no distance without a place; no time analysis without a date. One broken date must not stop the monthly run |
| 4 | Tier 1: for each source category (`producer`, `user`, `presumptive`) the distance to the nearest source in km and the number of sources at 0–5, 5–25 and 25–50 km | the model's hypothesis: contamination falls with the distance to a source and rises with the number of sources nearby. The bands are disjoint, so the counts don't repeat each other |
| 5 | Tier 2: the same four features per presumptive sector (falls back to `type` without a sector), 17 groups today | sectors differ in how much PFAS they use (e.g. airports with firefighting foam vs. other industry); the model can weigh them separately |
| 6 | Haversine distances with a BallTree (scikit-learn)                       | coordinates are on a sphere; the tree finds the neighbours in O(n log m) instead of comparing 730,636 measurements with ~1,500 sources pair by pair                |
| 7 | Column names from the sector names: lowercase, `_`, at most 49 characters | valid identifiers in BigQuery and PostgreSQL (PostgreSQL cuts names at 63 characters); a collision or an empty name fails the transform |
| 8 | `location_id`: dense rank of the unique (`lat`, `lon`)                    | the join key to the facility tokens; about 39,000 locations for 730,636 measurements                                                   |
| 9 | Facility tokens: the 32 nearest facilities within 100 km per location, with `distance_km` and the bearing as `bearing_sin`, `bearing_cos` | input for a model that weighs single facilities (e.g. by direction); with 32, the median location keeps all its facilities within 50 km. Sine and cosine encode the angle without a jump at 360° |
| 10| `date` to a timestamp, `year` to an integer, numbers downcast             | typed columns for BigQuery (TIMESTAMP, INT64) and the partitioning; smaller files                                                  |

The column contract with `pfas_trace` is described in [`docs/feature-parity.md`](docs/feature-parity.md).

## Data model

| Table                   | Grain: one row is ...                                                                                             | Rows (2026-12)    |
|-------------------------|-------------------------------------------------------------------------------------------------------------------|-------------------|
| `pfas_features`         | one measurement in mainland France: one analysis of one sample at one place and date, as published by the source | 730,636           |
| `pfas_facility_tokens`  | one facility near one measurement location: (`location_id`, `rank`), rank 1 = nearest                             | 1,220,321         |
| `pfas_ingestion_state`  | the last publication (a single row): hash and key of the raw file, time                                            | 1                 |

**Facts and dimensions.** `pfas_features` is the fact table: the measure is `pfas_sum` (the label), the keys are
`location_id` and `date`, and `matrix`, `unit`, `name` and `city` describe the measurement. Conceptually there are
three dimensions:

- **location** (`location_id`, `lat`, `lon`, and all proximity features, which depend on the place only),
- **date** (`date`, `year`),
- **facility** (`source_group`, `category`, `type`), linked to the locations through `pfas_facility_tokens`, a bridge
  table with `distance_km` and the bearing as the measures of the pair.

**Why no physical star schema** (planned in v0.1): the only consumer is the training of an ML model, which needs one
row per sample with all features. With a star schema every training run would join the location features back onto
the measurements. The wide table repeats the location features for every measurement of a location (18.7 on
average); the whole table is 0.55 GB, so that is cheap, while every read saves the join. The token table stays
separate because it has another grain (up to 32 rows per location) and is only needed by one kind of model.

## Partitioning and clustering

`load` creates the BigQuery tables with this layout (`repository/features.py`, `storage/bigquery.py`):

| Table                  | Partitioning               | Clustering              | Expected queries                                                                         |
|------------------------|----------------------------|-------------------------|------------------------------------------------------------------------------------------|
| `pfas_features`        | by year of `date` (17 partitions, 15k–79k rows each) | `matrix`, `location_id` | trends over years, recent data only; one medium at a time (e.g. drinking water); joins to the tokens on `location_id`; `pfas_trace` reads everything |
| `pfas_facility_tokens` | none                       | `location_id`           | joined on `location_id`, looked up per location                                          |
| `pfas_ingestion_state` | none                       | none                    | one row                                                                                  |

- **Year, not day or month:** the 731k rows span 2010–2026. Daily partitions would be tiny (about 120 rows), and
  BigQuery stores and plans every partition separately. Yearly partitions match the typical filter ("since 2024",
  "per year").
- **`matrix` first, then `location_id`:** `matrix` is a filter (one medium at a time: the units differ per medium,
  so analyses don't mix them) with only 10 values, so it prunes whole blocks; within a medium, `location_id` keeps the
  rows of one place together for the join to the tokens.
- **Tokens not partitioned:** no time column and only 121 MB; partitions would only add overhead.
- **Trade-off:** the table is about 0.55 GB, so the savings are small in money. A full read (`pfas_trace`) scans
  everything either way. A query on recent years scans a fraction (dry run, bytes BigQuery bills at most):

| Query                                                  | Before (no layout) | After      |
|--------------------------------------------------------|--------------------|------------|
| one year, all columns                                  | 526.2 MiB          | 41.3 MiB   |
| since 2024, drinking water, average per location       | 26.4 MiB           | 5.8 MiB    |
| since 2024, drinking water, joined to the 5 nearest facilities | 87.0 MiB   | 66.4 MiB   |
| everything (`pfas_trace`)                              | 526.2 MiB          | 527.3 MiB  |

The dry run counts partitions only; clustering lowers the bytes billed further when the query runs.

A load job can't change the layout of an existing table, so `load` drops a table whose layout differs and creates it
again (once, after a layout change; that one replacement is not atomic).

PostgreSQL (`TARGET=local`) has no partitioning or clustering here: the local tables are only for development.

## Orchestration

The Kestra flow `import` (`docker/kestra/files/flows/main_pfas-trace.import.yml`) runs:

```text
extract ──► If: changed or force ──► transform ──► load ──► verify
                     └── unchanged: skip ───────────────────────┘
```

| Requirement   | How                                                                                                                             |
|---------------|---------------------------------------------------------------------------------------------------------------------------------|
| Schedule      | `@monthly` (the 1st, 00:00 UTC). If Kestra was not running then, it runs once when it starts again (`recoverMissedSchedules: LAST`) |
| Dependencies  | sequential tasks; `transform` and `load` only if `extract` reports `changed` or the input `force` is set; `verify` always       |
| Retries       | `extract`, `transform`, `load`: 3 attempts with exponential backoff (`interval: PT1M`, `maxInterval: PT10M`); each attempt is a new execution of `step`. Each step is idempotent: it overwrites its file or replaces the whole table. `verify` has none: a failed check fails again |
| Concurrency   | one execution at a time (`concurrency: limit 1, QUEUE`): two runs would write the same files and tables                         |
| Reruns        | "Execute" with `force = true` reprocesses the current snapshot, e.g. after a change of the transform code. A failed execution can be restarted from the failed task ("Restart" in the UI) |
| Backfills     | Kestra can backfill the schedule, but the source only serves its current snapshot: a backfill for an old month would load today's data. Old snapshots are kept as versions of the raw file instead, see below |
| Outputs       | every step's result (`changed`, `sha256`, `rows`, `checks`, ...) is an output of its task in `import`                           |

**Reprocessing an old snapshot** (the backfill for this source, `TARGET=cloud`): restore an older version of the raw
file, then "Execute" the flow `import` with `download = false`:

```bash
gcloud storage ls --all-versions gs://<GCP_PROJECT_ID>-raw/last_download.parquet   # lists name#generation
gcloud storage cp "gs://<GCP_PROJECT_ID>-raw/last_download.parquet#<generation>" gs://<GCP_PROJECT_ID>-raw/last_download.parquet
```

With `download = false`, `extract` hashes the restored file instead of downloading the source
(`pfas_import extract --no-download`). It differs from the published one, so `transform` and `load` publish it and
`verify` checks it. The next scheduled run downloads the current snapshot again and publishes it in turn.

## Running steps manually

For development, the same steps run on the host with [uv](https://docs.astral.sh/uv/):

```bash
uv run --env-file .env pfas_import extract
uv run --env-file .env pfas_import transform   # always transforms; in Kestra it is skipped if unchanged
uv run --env-file .env pfas_import load
uv run --env-file .env pfas_import verify
```

They use `TARGET` from `.env`. With `TARGET=cloud`, BigQuery uses your gcloud login
(`gcloud auth application-default login`).

Every command writes log lines for a terminal by default (`--output text`). The Kestra flow runs
`pfas_import --output kestra <command>` instead: the logs become Kestra log lines with their real level, and the
results (`changed`, `sha256`, `size_bytes`, `rows`, `checks`, ...) become the task outputs.

With `TARGET=local`, the Parquet files go to S3 or to a local folder, set by `OBJECT_STORE` in `.env`: `auto`
(default) uses S3 if `FSSPEC_S3_ENDPOINT_URL` or `FSSPEC_S3_KEY` is set, otherwise the folder `LOCAL_DATA_DIR`
(default `data/`), with one subfolder per bucket (e.g. `data/raw/last_download.parquet`).

# Verify the result

`pfas_import verify` checks the two published tables, `pfas_features` and `pfas_facility_tokens`: each must hold
exactly the content of its import file (`import/last_import.parquet`, `import/last_facility_tokens.parquet`), and
their values must make sense. `docs/feature-parity.md` describes both tables. It is independent of the other steps:
it reads the import file and the published table itself and shares no logic with `transform` or `load`, so it can run
at any time, and a bug in the transform cannot hide itself. The Kestra flow runs it at the end of every execution.

```bash
uv run --env-file .env pfas_import verify  # TARGET from .env: PostgreSQL (local) or BigQuery (cloud)
```

Every check prints one line: `PASS`, `WARN` (a warning, never fails) or `FAIL` (an error). The command exits with
`1` if an error check fails, so the Kestra execution turns red. The published data stays as it is for
investigation, nothing is rolled back. In Kestra, the task also has the outputs `checks`, `passed`, `warnings` and
`errors`.

Expected output (source downloaded 2026-12-10, 730,636 rows, 92 columns; the counts change with the monthly source):

```text
PASS  published table exists
PASS  schema: base and tier-1 feature columns are present
PASS  schema: every tier-2 prefix has a distance and three band columns
PASS  reconciliation: row count equals the import file
...
PASS  producer: nearest distance agrees with the band counts
...
PASS  matrix is a known value
WARN  rows are unique without pfas_sum (the label)  (28522: 15819 groups, 9372 with different pfas_sum)
PASS  facility tokens: published table exists
...
PASS  facility tokens: every location_id exists in the feature table
91 of 92 checks passed, 1 warnings, 0 errors
```

The warning is expected: the source has separate analyses (their per-compound values differ) at the same place and
date. They stay in the table, `pfas_sum = 0` (no PFAS detected) included.

## Checks

| Check                                                    | Severity | Fails when                                                                                       |
|----------------------------------------------------------|----------|--------------------------------------------------------------------------------------------------|
| published table exists                                   | error    | `pfas_features` is missing in the target                                                         |
| schema: base and tier-1 feature columns are present      | error    | one of `date, year, lat, lon, name, city, pfas_sum, matrix, unit, type, sector, location_id` or a `producer_*`, `user_*`, `presumptive_*` column is missing (contract with the data science project) |
| schema: every tier-2 prefix has a distance and three band columns | error | a presumptive sector lacks `_distance_min` or one of `_count_0_5km`, `_count_5_25km`, `_count_25_50km` |
| reconciliation: row count equals the import file         | error    | rows were lost or added                                                                          |
| reconciliation: column names equal the import file       | error    | a column is missing or renamed (e.g. PostgreSQL cuts names longer than 63 characters)            |
| reconciliation: non-NULL count per column equals the import file | error | values were lost to NULL                                                                  |
| reconciliation: sum per numeric column equals the import file | error | a value changed (relative tolerance 1e-9)                                                   |
| reconciliation: date range equals the import file        | error    | min or max `date` differs                                                                        |
| no NULL in date, year, lat, lon, name, pfas_sum, matrix, unit, location_id | error | a required value is missing (`city` and `sector` may be NULL)                     |
| coordinates in mainland France                           | error    | a row is outside lat 41.3..51.1, lon -5.2..9.6 (mainland France with Corsica)                    |
| pfas_sum is not negative                                 | error    | `pfas_sum < 0` (0 is valid: nothing detected)                                                    |
| date is not in the future                                | error    | `date` after today                                                                               |
| year equals the year of date                             | error    | `year` differs from the year of `date`                                                           |
| `<prefix>`: distance within 0..20,038 km                 | error    | a nearest-source distance is negative or longer than half the Earth's circumference              |
| `<prefix>`: band counts are whole numbers >= 0           | error    | a source count is NULL, negative or fractional                                                   |
| `<prefix>`: nearest distance agrees with the band counts | error    | e.g. the nearest source is 2 km away but no source is counted within 5 km (1 m tolerance)        |
| unit is a known value                                    | warning  | `unit` is not one of `ng/l`, `ng/kg dw`, `ng/kg fw`, `ng/kg`                                     |
| matrix is a known value                                  | warning  | `matrix` is not one of the 10 known matrices                                                     |
| rows are unique without pfas_sum (the label)             | warning  | rows are equal in every column except `pfas_sum`; the detail counts the groups with different `pfas_sum` |

The three `<prefix>` checks run for every source category: `producer`, `user`, `presumptive` and each presumptive
sector (tier 2).

The facility token table gets its own block; every check name starts with `facility tokens:`:

| Check                                                    | Severity | Fails when                                                                                       |
|----------------------------------------------------------|----------|--------------------------------------------------------------------------------------------------|
| published table exists, schema                           | error    | `pfas_facility_tokens` or one of its 8 columns is missing                                        |
| reconciliation: ... (as above)                           | error    | the table differs from `import/last_facility_tokens.parquet`                                     |
| no NULL in location_id, rank, ...                        | error    | a token value is missing                                                                         |
| rank is a whole number in 1..32                          | error    | `rank` out of range or fractional                                                                |
| distance within 0..100 km                                | error    | a facility is further than the 100 km horizon (1 m tolerance)                                    |
| bearing_sin / bearing_cos within -1..1, sin² + cos² = 1  | error    | the bearing is not a unit vector                                                                 |
| (location_id, rank) is unique                            | error    | a location has two tokens with the same rank                                                     |
| ranks are consecutive from 1 and sorted by distance      | error    | a rank is skipped, or a higher rank is closer than the rank before it                            |
| every location_id exists in the feature table            | error    | a token points to a location that `pfas_features` does not have                                  |

## Run the checks in pgAdmin or the BigQuery console

The rule checks (all except "published table exists", schema and reconciliation) are one SQL query per table.
Print both for the current columns and paste them into the pgAdmin Query Tool (database `pfas_import`) or, with
`TARGET=cloud`, the BigQuery console:

```bash
uv run --env-file .env pfas_import verify --print-sql
```

It returns one row per check, `failures = 0` means PASS.

The tests in `test/test_verification.py` break a small table on purpose (a dropped row, a negative distance, a
missing column, ...) and show that every check fails as it should: `make test`.

## Verification queries

For the BigQuery console (replace `<project>` with `GCP_PROJECT_ID`) or `bq query --nouse_legacy_sql '...'`:

```sql
-- 1. The publication: rows, locations, period, when
SELECT COUNT(*) AS measurements, COUNT(DISTINCT location_id) AS locations, MIN(date) AS first, MAX(date) AS last
FROM `<project>.pfas_import.pfas_features`;
SELECT * FROM `<project>.pfas_import.pfas_ingestion_state`;

-- 2. The grain: 0 duplicate (location_id, rank) and 0 tokens without a measurement location
SELECT COUNT(*) - COUNT(DISTINCT FORMAT('%d/%d', location_id, rank)) AS duplicate_tokens,
       COUNTIF(location_id NOT IN (SELECT location_id FROM `<project>.pfas_import.pfas_features`)) AS orphan_tokens
FROM `<project>.pfas_import.pfas_facility_tokens`;

-- 3. The layout: PARTITION BY and CLUSTER BY in the DDL, rows per partition
SELECT table_name, ddl FROM `<project>.pfas_import.INFORMATION_SCHEMA.TABLES`;
SELECT partition_id, total_rows FROM `<project>.pfas_import.INFORMATION_SCHEMA.PARTITIONS`
WHERE table_name = 'pfas_features' ORDER BY partition_id;

-- 4. The use case: median PFAS in drinking water by the distance to the nearest PFAS producer
SELECT CASE WHEN producer_distance_min < 5 THEN '0-5 km' WHEN producer_distance_min < 25 THEN '5-25 km'
            WHEN producer_distance_min < 50 THEN '25-50 km' ELSE '>= 50 km' END AS distance,
       COUNT(*) AS measurements, APPROX_QUANTILES(pfas_sum, 2)[OFFSET(1)] AS median_ng_l
FROM `<project>.pfas_import.pfas_features`
WHERE matrix = 'Drinking water' AND unit = 'ng/l'
GROUP BY distance ORDER BY MIN(producer_distance_min);
```

Expected: query 2 returns `0, 0`; query 3 shows a yearly `PARTITION BY` on `date` and `CLUSTER BY matrix,
location_id` for `pfas_features`, and one partition per year from 2010 to 2026.

## Evidence from a cloud run

Screenshots of 2026-12-10, against the GCP project `pfas-trace` (the local Kestra 1.1 with `TARGET=cloud`; the server
atc.darker.dev runs the same flows).

The flow `import` with a new source file: `extract`, `transform`, `load` and `verify`, 6 minutes.

![Kestra execution of import](docs/evidence/kestra-run-gantt.png)

The `verify` log of that run: 91 of 92 checks passed, the one warning is the expected duplicate rows (see above).

![verify log](docs/evidence/kestra-verify-log.png)

`pfas_features` in BigQuery: partitioned by year on `date`, clustered by `matrix, location_id`, 730,636 rows in 17
partitions.

![BigQuery table details](docs/evidence/bigquery-pfas-features-details.png)

The dry run of "since 2024, drinking water, average per location" from
[Partitioning and clustering](#partitioning-and-clustering): 5.8 MB of 527 MB.

![BigQuery dry run](docs/evidence/bigquery-dry-run.png)

A run with `download = false` ([reprocessing an old snapshot](#orchestration)): `extract` hashes the raw file in the
bucket instead of downloading the source. Here it was the published one, so `transform` and `load` were skipped.

![extract without download](docs/evidence/kestra-backfill-no-download.png)

# Known limitations

- **One Kestra per GCP project.** Every Kestra instance schedules the flow monthly, and the concurrency limit only
  holds within one instance. A local stack with `TARGET=cloud` on `pfas-trace` publishes to the same buckets and
  dataset as the server atc.darker.dev. The runs replace the tables as a whole, so the result stays consistent, but
  the work is done twice. For development against the cloud, use another `GCP_PROJECT_ID`.
- **No transaction across BigQuery tables.** `load` replaces the features, then the facility tokens, then the
  ingestion state. If a later load fails, the two tables are from different runs until the retry or the next run;
  `verify` reports it (the token table no longer equals its import file) and the execution turns red. PostgreSQL
  writes all three in one transaction.
- **`location_id` is not stable across publications**: it is a rank of the coordinates of the current snapshot. Join
  the two tables of the same publication only.
- **No history in the warehouse.** The tables hold the current snapshot only; earlier snapshots exist as versions of
  the files in the buckets (the last 12 versions: a year of monthly runs, fewer if the flow is also run by hand).
- **A new transform version needs `force`.** Change detection looks at the source file only; after a code change,
  run the flow with `force = true`.
- **Production depends on one server.** Kestra runs on the server atc.darker.dev, not in GCP: if it is down on the
  1st, the run is made up once when it is back ([Orchestration](#orchestration)). A change merged to `main` reaches
  it with the next flow sync (at most 15 minutes) and the next image build.
- Service account keys may be blocked by your organisation; see [Credentials](#credentials) for the fallback.
- Windows only through WSL2.

# Development

## Linting

This project uses [ruff](https://docs.astral.sh/ruff/) as linter.

```shell
make lint-ci  # check once, as the CI does (uv run ruff check)
make lint     # keeps running until Ctrl+C: checks on every change and fixes what it can (--watch --fix)
```

## Testing

This project uses [pytest](https://docs.pytest.org/) as testing framework.
Run all tests in the `test/` folder using the following command:

```sh
make test
# or
uv run pytest
```

The CI (`.github/workflows/ci.yml`) runs `make ci` (lint and tests) on every push and pull request.

# License

proprietary (for now)
