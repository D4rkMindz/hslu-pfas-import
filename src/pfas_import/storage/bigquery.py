"""BigQuery store (TARGET=cloud): GCP_PROJECT_ID.BIGQUERY_DATASET.<table>, for the features and the
ingestion state (`repository/ingestion_state.py`). The dataset belongs to Terraform (infra/), the tables
to the code.

Authenticates via Application Default Credentials: `gcloud auth application-default login` locally, or
GOOGLE_APPLICATION_CREDENTIALS pointing at a service account key file.
"""
import datetime as dt
import logging
import time
from collections.abc import Mapping, Sequence
from typing import Any

import pandas as pd
from google.api_core.exceptions import NotFound
from google.cloud import bigquery

from pfas_import.domain.sql_dialect import BIGQUERY
from pfas_import.storage.base import NO_LAYOUT, FeatureStore, Layout

logger = logging.getLogger(__name__)


class BigQueryStore(FeatureStore):
    dialect = BIGQUERY

    def __init__(self, client: bigquery.Client, project: str, dataset: str):
        self.client = client
        self.project = project
        self.dataset = dataset

    def close(self) -> None:
        self.client.close()

    def table_id(self, table: str) -> str:
        return f"{self.project}.{self.dataset}.{table}"

    def describe(self, table: str) -> str:
        return f"BigQuery {self.table_id(table)}"

    def table_sql(self, table: str) -> str:
        return BIGQUERY.quote(self.table_id(table))

    def columns(self, table: str) -> list[str]:
        try:
            return [field.name for field in self.client.get_table(self.table_id(table)).schema]
        except NotFound:
            return []

    def query(self, sql: str, params: Mapping[str, str] | None = None) -> list[Sequence[Any]]:
        """`params` are STRING query parameters, referenced as @name in `sql`."""
        job_config = bigquery.QueryJobConfig(
            query_parameters=[
                bigquery.ScalarQueryParameter(name, "STRING", value) for name, value in (params or {}).items()
            ]
        )
        return [tuple(row.values()) for row in self.client.query(sql, job_config=job_config).result()]

    def replace(self, table: str, df: pd.DataFrame, layout: Layout = NO_LAYOUT) -> None:
        """Replace the table with `df` in one load job, partitioned and clustered as `layout` says."""
        destination = self.table_id(table)
        partitioning = _partitioning(layout)
        self._drop_if_layout_changed(destination, partitioning, layout.cluster_by)
        self._load(df, destination, _new_table_config(layout))

    def replace_partition(
        self, table: str, df: pd.DataFrame, column: str, value: dt.date, layout: Layout = NO_LAYOUT
    ) -> None:
        """One load job into the partition `table$YYYYMMDD` with WRITE_TRUNCATE: it replaces that
        partition only, atomically. The first load creates the table with `layout`."""
        destination = self.table_id(table)
        try:
            existing = self.client.get_table(destination)
        except NotFound:
            self._load(df, destination, _new_table_config(layout))
            return

        # The load must name every column of the table: the ones earlier partitions have and `df` lacks
        # are NULL here, with the table's type (a None column has no type of its own).
        missing = [field for field in existing.schema if field.name not in df.columns]
        df = df.assign(**{field.name: None for field in missing})
        job_config = bigquery.LoadJobConfig(
            write_disposition=bigquery.WriteDisposition.WRITE_TRUNCATE,
            schema=[bigquery.SchemaField(f.name, f.field_type, mode=f.mode) for f in missing],
            schema_update_options=[bigquery.SchemaUpdateOption.ALLOW_FIELD_ADDITION],
        )
        self._load(df, f"{destination}${value:%Y%m%d}", job_config)

    def _load(self, df: pd.DataFrame, destination: str, job_config: bigquery.LoadJobConfig) -> None:
        logger.info("Starting BigQuery load: %s rows -> %s", len(df), destination)
        started_at = time.monotonic()

        self.client.load_table_from_dataframe(df, destination, job_config=job_config).result()

        logger.info("BigQuery load completed: %s rows in %.1f s", len(df), time.monotonic() - started_at)

    def _drop_if_layout_changed(
        self, destination: str, partitioning: bigquery.TimePartitioning | None, cluster_by: tuple[str, ...]
    ) -> None:
        """A load job can't change the partitioning or clustering of an existing table, so a table with
        another layout is dropped first. Only happens once after a layout change, and only then is the
        replacement not atomic."""
        try:
            existing = self.client.get_table(destination)
        except NotFound:
            return

        def spec(p: bigquery.TimePartitioning | None) -> tuple[str, str | None] | None:
            return (p.type_, p.field) if p else None

        same_clustering = tuple(existing.clustering_fields or ()) == cluster_by
        if spec(existing.time_partitioning) == spec(partitioning) and same_clustering:
            return

        logger.warning("Layout of %s changed; dropping it before the load (not atomic this once)", destination)
        self.client.delete_table(destination)


def _partitioning(layout: Layout) -> bigquery.TimePartitioning | None:
    if not layout.partition_by:
        return None
    return bigquery.TimePartitioning(type_=layout.partition_unit, field=layout.partition_by)


def _new_table_config(layout: Layout) -> bigquery.LoadJobConfig:
    """WRITE_TRUNCATE only takes effect once the job succeeds, so a failed load leaves the previous table
    intact - the BigQuery equivalent of the atomic rebuild in `storage/postgres.py`."""
    return bigquery.LoadJobConfig(
        write_disposition=bigquery.WriteDisposition.WRITE_TRUNCATE,
        autodetect=True,
        time_partitioning=_partitioning(layout),
        clustering_fields=list(layout.cluster_by) or None,
    )
