"""The ingestion state: `pfas_publications`, one row per publication (a dimension of the published tables),
in the store TARGET selects. PostgreSQL for TARGET=local, BigQuery for TARGET=cloud (`repository/factory.py`
picks it).

A row is the key of a publication (`publication_date`), the hash and key of the raw file it was made from,
the columns of its feature table and when it was published. `extract` compares the hash of the latest one;
`verify` compares the feature columns with the previous one.
"""
import datetime as dt
import logging
from collections.abc import Sequence
from contextlib import AbstractContextManager, nullcontext
from typing import TYPE_CHECKING, Protocol

from psycopg import sql

from pfas_import.storage.postgres import PostgresStore

if TYPE_CHECKING:
    from pfas_import.storage.bigquery import BigQueryStore

logger = logging.getLogger(__name__)

STATE_TABLE: str = "pfas_publications"


class IngestionStateRepository(Protocol):
    def transaction(self) -> AbstractContextManager[None]:
        """The store's transaction, shared with a FeatureRepository on the same store (factory.publication)."""
        ...

    def previous_sha256(self) -> str | None:
        """The raw file hash of the latest publication."""
        ...

    def save(self, publication_date: dt.date, sha256: str, source_key: str, feature_columns: Sequence[str]) -> None:
        """Record the publication; a second one with the same date replaces the first."""
        ...


def _log_previous(previous: str | None) -> str | None:
    if previous:
        logger.info("Previous successful SHA-256: %s", previous)
    else:
        logger.info("No previous successful ingestion found.")
    return previous


class PostgresIngestionState:
    def __init__(self, store: PostgresStore, table: str = STATE_TABLE):
        self.store = store
        self.table = sql.Identifier(store.schema, table)

    def transaction(self) -> AbstractContextManager[None]:
        return self.store.transaction()

    def _ensure_table(self) -> None:
        self.store.execute(
            sql.SQL("""
                CREATE TABLE IF NOT EXISTS {} (
                    publication_date DATE PRIMARY KEY,
                    source_sha256 CHAR(64) NOT NULL,
                    source_key TEXT NOT NULL,
                    feature_columns TEXT NOT NULL,
                    published_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
            """).format(self.table)
        )

    def previous_sha256(self) -> str | None:
        logger.info("Reading hash of the last successful ingestion from PostgreSQL.")

        with self.store.transaction():
            self._ensure_table()
            row = self.store.execute(
                sql.SQL("SELECT source_sha256 FROM {} ORDER BY publication_date DESC LIMIT 1").format(self.table)
            ).fetchone()

        return _log_previous(row[0].strip() if row and row[0] else None)

    def save(self, publication_date: dt.date, sha256: str, source_key: str, feature_columns: Sequence[str]) -> None:
        logger.info("Recording publication %s", publication_date)

        with self.store.transaction():
            self._ensure_table()
            self.store.execute(
                sql.SQL("""
                    INSERT INTO {} (publication_date, source_sha256, source_key, feature_columns, published_at)
                    VALUES (%s, %s, %s, %s, NOW())
                    ON CONFLICT (publication_date)
                    DO UPDATE SET
                        source_sha256 = EXCLUDED.source_sha256,
                        source_key = EXCLUDED.source_key,
                        feature_columns = EXCLUDED.feature_columns,
                        published_at = EXCLUDED.published_at
                """).format(self.table),
                (publication_date, sha256, source_key, ",".join(feature_columns)),
            )


class BigQueryIngestionState:
    """Same columns as in PostgreSQL. The table is created on the first `save`.

    BigQuery has no transaction spanning the published tables and this one: `load` publishes the tables
    first and saves the state last. If a step in between fails, the next run sees the old hash and
    publishes again, which is safe because it replaces the same publication.
    """

    def __init__(self, store: BigQueryStore, table: str = STATE_TABLE):
        self.store = store
        self.table = table

    def transaction(self) -> AbstractContextManager[None]:
        return nullcontext()

    def previous_sha256(self) -> str | None:
        logger.info("Reading hash of the last successful ingestion from %s.", self.store.describe(self.table))

        if not self.store.columns(self.table):
            return _log_previous(None)

        rows = self.store.query(
            f"SELECT source_sha256 FROM {self.store.table_sql(self.table)} ORDER BY publication_date DESC LIMIT 1"
        )
        return _log_previous(rows[0][0] if rows and rows[0][0] else None)

    def save(self, publication_date: dt.date, sha256: str, source_key: str, feature_columns: Sequence[str]) -> None:
        logger.info("Recording publication %s", publication_date)

        table = self.store.table_sql(self.table)
        # One script; the MERGE is atomic: the table holds the new row or, if the job fails, the rows before.
        self.store.query(
            f"""
            CREATE TABLE IF NOT EXISTS {table} (
                publication_date DATE NOT NULL, source_sha256 STRING NOT NULL, source_key STRING NOT NULL,
                feature_columns STRING NOT NULL, published_at TIMESTAMP NOT NULL
            );
            MERGE {table} AS publications
            USING (
                SELECT DATE(@publication_date) AS publication_date, @sha256 AS source_sha256,
                       @source_key AS source_key, @feature_columns AS feature_columns,
                       CURRENT_TIMESTAMP() AS published_at
            ) AS publication
            ON publications.publication_date = publication.publication_date
            WHEN MATCHED THEN UPDATE SET
                source_sha256 = publication.source_sha256, source_key = publication.source_key,
                feature_columns = publication.feature_columns, published_at = publication.published_at
            WHEN NOT MATCHED THEN INSERT ROW
            """,
            {
                "publication_date": publication_date.isoformat(),
                "sha256": sha256,
                "source_key": source_key,
                "feature_columns": ",".join(feature_columns),
            },
        )
