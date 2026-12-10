# Orchestrator

## Context

The application requires to be managed by an orchestrator. This orchestrator must be able to at least do the following:

- Run python scripts to download data
- Manage downloaded data in a storage
- Manage the import of the downloaded data into a structured format (PostgreSQL database / GCP Cloud Storage)
- Allow scheduling

From the project requirements and the pipeline as built, it must also:

- run in the docker compose stack, next to PostgreSQL and SeaweedFS (midterm), and on a server for production
- retry failed steps, rerun the pipeline on demand (`force`) and allow reruns of a failed step
- never run two executions at once: they would write the same files and tables
- pass settings and secrets to the steps without committing them

## Decision

In SW05 the orchestrator [Kestra](https://kestra.io/) was introduced. Since it's compatible with this project by
providing a [docker compose](https://kestra.io/docs/installation/docker-compose) setup, we decided to go ahead with this
orchestrator.

What decided it, in the order it mattered for this pipeline:

1. **Every step runs as a container of the pipeline image** (Docker task runner). Kestra itself needs none of the
   pipeline's Python dependencies (pandas, scikit-learn, the GCP clients). The image is built from the one
   `Dockerfile`, locally by docker compose and for the production server by GitHub Actions.
2. **The requirements are built in, as configuration:** the monthly schedule with `recoverMissedSchedules`, retries with
   exponential backoff, the concurrency limit, subflows (the task settings are written once, in `step`), the KV store
   for settings, secrets for passwords and keys, task outputs, and restarts and backfills in the UI.
3. **Flows are YAML files in git** (`docker/kestra/files/flows/`). The local stack reloads them on change, and the
   production server syncs them from the repository, so the repository is the only source of the flows.
4. **Small footprint in docker compose:** one Kestra container and its PostgreSQL.
5. It was taught in the module, so instructors and peer reviewers know it.

## Considered alternatives

| Alternative    | Why not                                                                                                                                                                                         |
|----------------|-------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| Apache Airflow | DAGs are Python code that the scheduler parses, so the pipeline's code or a Docker operator has to be wired into Airflow's environment; the compose setup has several services (scheduler, web server, workers, metadata database). More to run and to configure for a pipeline of four sequential steps. |
| Dagster        | Strong for asset lineage, but the pipeline would be rewritten as Dagster assets in Python and loaded by Dagster; our steps are a CLI in a container, which Kestra runs as they are.              |
| Prefect        | Flows are Python functions with decorators, run by a worker; same objection as Dagster: the orchestration would move into the pipeline's code.                                                  |
| GitHub Actions | No server to run, but scheduled workflows of a public repository are disabled after 60 days without activity, jobs are limited to 6 hours, and every run starts without state or cache. It also gives no UI for reruns with inputs or for task outputs. Used for CI and the image build instead. |
| cron           | Only the schedule: no retries, no concurrency limit, no run history, no UI.                                                                                                                       |

## Consequences

### Compose setup

The docker compose setup requires a PostgreSQL database itself. The PFAS import application itself also requires a
PostgreSQL database, therefore to avoid potential conflicts and keep upgrades between applications without a shared 
liability (a shared database), two database containers are setup.

### Trade-offs

- **The flow logic is not unit-tested.** It is YAML with Pebble expressions, so it is kept minimal (one `If`); the
  logic is in the Python CLI, which is tested (`make test`).
- **Docker socket.** To start the step containers, the local Kestra mounts `/var/run/docker.sock` and runs as root.
  That is acceptable for development only; the ports are published on `127.0.0.1` only.
- **Two Kestra versions.** The local stack runs Kestra 1.1, the production server Kestra 2.0. The flows avoid what
  differs between them (e.g. `command` is a STRING input: Kestra 1.1 drops a SELECT input passed to a subflow).
- **Production depends on one server** that is not in GCP; see the README, Known limitations.
