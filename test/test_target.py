"""TARGET=local|cloud: required settings per target, the backends `repository/factory.py` picks, and the
BigQuery ingestion state. No infrastructure: the cloud backends are only constructed, never called."""
import datetime as dt
from types import SimpleNamespace

import pandas as pd
import pytest
from google.api_core.exceptions import NotFound
from google.cloud import bigquery
from pydantic import ValidationError
from s3fs import S3FileSystem

from pfas_import.config import GCS_S3_ENDPOINT, Settings
from pfas_import.repository import factory
from pfas_import.repository.ingestion_state import STATE_TABLE, BigQueryIngestionState
from pfas_import.storage.base import Layout
from pfas_import.storage.bigquery import BigQueryStore

CLOUD = {"TARGET": "cloud", "GCP_PROJECT_ID": "my-project", "GCS_HMAC_ACCESS_ID": "id", "GCS_HMAC_SECRET": "s"}


@pytest.fixture(autouse=True)
def fresh_object_store(monkeypatch):
    # Settings also reads the process environment (CI sets S3_*/POSTGRES_* job-wide), so clear every variable
    # it knows: the tests here express "not set" by leaving a value out.
    for name, field in Settings.model_fields.items():
        monkeypatch.delenv(field.alias or name.upper(), raising=False)
    factory.object_store.cache_clear()
    yield
    factory.object_store.cache_clear()


def settings(**values) -> Settings:
    return Settings(_env_file=None, **values)  # pyright: ignore[reportCallIssue]


class TestSettings:
    def test_local_is_the_default(self, install_settings):
        assert install_settings().target == "local"

    def test_local_needs_buckets_and_postgres(self):
        with pytest.raises(ValidationError, match="TARGET=local needs S3_RAW_BUCKET, S3_IMPORT_BUCKET, POSTGRES_HOST"):
            settings()

    def test_cloud_needs_project_and_hmac_key_but_no_postgres(self):
        with pytest.raises(ValidationError, match="TARGET=cloud needs GCP_PROJECT_ID, GCS_HMAC_ACCESS_ID"):
            settings(TARGET="cloud")

        assert settings(**CLOUD).postgres_host is None

    def test_empty_value_counts_as_not_set(self):
        """The Kestra flow passes the other target's settings as empty values."""
        with pytest.raises(ValidationError, match="GCP_PROJECT_ID"):
            settings(**{**CLOUD, "GCP_PROJECT_ID": ""})

    def test_empty_value_means_the_default(self, install_settings):
        """Locally, the flow passes BIGQUERY_* empty."""
        local = install_settings(BIGQUERY_DATASET="", BIGQUERY_LOCATION="", POSTGRES_PORT="")

        assert (local.bigquery_dataset, local.bigquery_location, local.postgres_port) == (
            "pfas_import", "europe-west6", "5432"
        )

    def test_rejects_other_targets(self):
        with pytest.raises(ValidationError):
            settings(**{**CLOUD, "TARGET": "online"})

    def test_local_buckets_come_from_env(self, install_settings):
        assert install_settings().buckets == ("raw", "import")

    def test_cloud_buckets_are_derived_from_the_project(self):
        """The same names as in infra/storage.tf."""
        assert settings(**CLOUD).buckets == ("my-project-raw", "my-project-import")


class TestFactory:
    def test_cloud_uses_gcs_through_the_s3_api(self, install_settings):
        install_settings(**CLOUD)

        store = factory.object_store()

        assert isinstance(store.fs, S3FileSystem)
        assert store.fs.endpoint_url == GCS_S3_ENDPOINT
        assert store.fs.key == "id"
        assert factory.dataset_files().raw_bucket == "my-project-raw"

    def test_cloud_ignores_object_store(self, install_settings, tmp_path):
        install_settings(**CLOUD, OBJECT_STORE="local", LOCAL_DATA_DIR=str(tmp_path))

        assert isinstance(factory.object_store().fs, S3FileSystem)

    def test_cloud_does_not_create_buckets(self, install_settings, monkeypatch):
        """Terraform owns the cloud buckets; the service account may not create any."""
        install_settings(**CLOUD)
        monkeypatch.setattr(factory, "dataset_files", lambda: pytest.fail("must not touch the buckets"))

        assert factory.ensure_buckets() is True


class FakeBigQuery:
    """Records the queries of `BigQueryIngestionState`; `columns` says whether the table exists."""

    def __init__(self, rows=(), exists=True):
        self.rows = list(rows)
        self.exists = exists
        self.queries: list[tuple[str, dict | None]] = []

    def describe(self, table):
        return f"BigQuery p.d.{table}"

    def table_sql(self, table):
        return f"`p.d.{table}`"

    def columns(self, table):
        return ["source_sha256"] if self.exists else []

    def query(self, sql, params=None):
        self.queries.append((sql, params))
        return self.rows


class TestBigQueryIngestionState:
    def test_no_table_means_no_previous_ingestion(self):
        store = FakeBigQuery(exists=False)

        assert BigQueryIngestionState(store).previous_sha256() is None  # pyright: ignore[reportArgumentType]
        assert store.queries == []

    def test_reads_the_previous_hash(self):
        store = FakeBigQuery(rows=[("abc",)])

        assert BigQueryIngestionState(store).previous_sha256() == "abc"  # pyright: ignore[reportArgumentType]

    def test_empty_table_means_no_previous_ingestion(self):
        assert BigQueryIngestionState(FakeBigQuery()).previous_sha256() is None  # pyright: ignore[reportArgumentType]

    def test_reads_the_hash_of_the_latest_publication(self):
        store = FakeBigQuery(rows=[("abc",)])

        BigQueryIngestionState(store).previous_sha256()  # pyright: ignore[reportArgumentType]

        assert "ORDER BY publication_date DESC LIMIT 1" in store.queries[0][0]

    def test_save_merges_the_publication_with_parameters(self):
        """A second publication on the same day replaces the row; the table is created on the first."""
        store = FakeBigQuery()

        BigQueryIngestionState(store).save(  # pyright: ignore[reportArgumentType]
            dt.date(2026, 12, 1), "abc", "last_download.parquet", ["publication_date", "pfas_sum"]
        )

        (sql, params), = store.queries
        assert f"CREATE TABLE IF NOT EXISTS `p.d.{STATE_TABLE}`" in sql
        assert f"MERGE `p.d.{STATE_TABLE}`" in sql
        assert "ON publications.publication_date = publication.publication_date" in sql
        assert params == {
            "publication_date": "2026-12-01",
            "sha256": "abc",
            "source_key": "last_download.parquet",
            "feature_columns": "publication_date,pfas_sum",
        }


class FakeClient:
    """A BigQuery client with at most one existing table; records deletes and the load job config."""

    def __init__(self, existing: bigquery.Table | None = None):
        self.existing = existing
        self.deleted: list[str] = []
        self.job_config: bigquery.LoadJobConfig | None = None

    def get_table(self, table_id):
        if self.existing is None:
            raise NotFound(table_id)
        return self.existing

    def delete_table(self, table_id):
        self.deleted.append(table_id)

    def load_table_from_dataframe(self, df, destination, job_config):
        self.df, self.destination, self.job_config = df, destination, job_config
        return SimpleNamespace(result=lambda: None)


def existing_table(partition_field=None, cluster_by=None) -> bigquery.Table:
    table = bigquery.Table("p.d.pfas_features")
    if partition_field:
        table.time_partitioning = bigquery.TimePartitioning(type_=bigquery.TimePartitioningType.YEAR, field=partition_field)
    table.clustering_fields = cluster_by
    return table


class TestBigQueryLayout:
    LAYOUT = Layout(partition_by="date", partition_unit="YEAR", cluster_by=("matrix", "location_id"))
    DF = pd.DataFrame({"date": pd.to_datetime(["2024-01-01"]), "matrix": ["Groundwater"], "location_id": [0]})

    def test_new_table_is_partitioned_by_year_and_clustered(self):
        client = FakeClient()

        BigQueryStore(client, "p", "d").replace("pfas_features", self.DF, self.LAYOUT)  # pyright: ignore[reportArgumentType]

        partitioning = client.job_config.time_partitioning  # pyright: ignore[reportOptionalMemberAccess]
        assert (partitioning.type_, partitioning.field) == ("YEAR", "date")
        assert client.job_config.clustering_fields == ["matrix", "location_id"]  # pyright: ignore[reportOptionalMemberAccess]
        assert client.deleted == []

    def test_table_with_the_same_layout_is_truncated_not_dropped(self):
        client = FakeClient(existing_table("date", ["matrix", "location_id"]))

        BigQueryStore(client, "p", "d").replace("pfas_features", self.DF, self.LAYOUT)  # pyright: ignore[reportArgumentType]

        assert client.deleted == []

    @pytest.mark.parametrize(("partition_field", "cluster_by"), [(None, None), ("date", ["location_id"])])
    def test_table_with_another_layout_is_dropped_first(self, partition_field, cluster_by):
        """A load job can't change the layout of an existing table (e.g. the unpartitioned one before)."""
        client = FakeClient(existing_table(partition_field, cluster_by))

        BigQueryStore(client, "p", "d").replace("pfas_features", self.DF, self.LAYOUT)  # pyright: ignore[reportArgumentType]

        assert client.deleted == ["p.d.pfas_features"]

    def test_no_layout_means_neither(self):
        client = FakeClient()

        BigQueryStore(client, "p", "d").replace("pfas_publications", self.DF)  # pyright: ignore[reportArgumentType]

        assert client.job_config.time_partitioning is None  # pyright: ignore[reportOptionalMemberAccess]
        assert client.job_config.clustering_fields is None  # pyright: ignore[reportOptionalMemberAccess]


class TestBigQueryHistory:
    DAY = dt.date(2026, 12, 1)
    LAYOUT = Layout(partition_by="publication_date", cluster_by=("location_id",))
    DF = pd.DataFrame({"publication_date": [DAY], "location_id": [0], "new_sector_distance_min": [1.0]})

    def replace(self, client: FakeClient) -> None:
        BigQueryStore(client, "p", "d").replace_partition(  # pyright: ignore[reportArgumentType]
            "pfas_features_history", self.DF, "publication_date", self.DAY, self.LAYOUT
        )

    def test_first_publication_creates_the_table_partitioned_by_day(self):
        client = FakeClient()

        self.replace(client)

        partitioning = client.job_config.time_partitioning  # pyright: ignore[reportOptionalMemberAccess]
        assert client.destination == "p.d.pfas_features_history"
        assert (partitioning.type_, partitioning.field) == ("DAY", "publication_date")
        assert client.job_config.clustering_fields == ["location_id"]  # pyright: ignore[reportOptionalMemberAccess]

    def test_later_publication_replaces_its_partition_only(self):
        """Older columns stay NULL in the new partition with their type; new columns are added."""
        table = bigquery.Table("p.d.pfas_features_history", schema=[
            bigquery.SchemaField("publication_date", "DATE"),
            bigquery.SchemaField("location_id", "INTEGER"),
            bigquery.SchemaField("former_sector_distance_min", "FLOAT"),
        ])
        client = FakeClient(table)

        self.replace(client)

        config = client.job_config
        assert client.destination == "p.d.pfas_features_history$20261201"
        assert config.write_disposition == "WRITE_TRUNCATE"  # pyright: ignore[reportOptionalMemberAccess]
        assert config.schema_update_options == ["ALLOW_FIELD_ADDITION"]  # pyright: ignore[reportOptionalMemberAccess]
        assert [(f.name, f.field_type) for f in config.schema] == [("former_sector_distance_min", "FLOAT")]  # pyright: ignore[reportOptionalMemberAccess]
        assert client.df["former_sector_distance_min"].isna().all()
        assert client.df["new_sector_distance_min"].tolist() == [1.0]
        assert client.deleted == []
