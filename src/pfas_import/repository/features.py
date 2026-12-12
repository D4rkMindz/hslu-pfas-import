"""The published tables, in the feature store TARGET selects: the features (fact), the facility tokens
(bridge), the facilities and the locations (dimensions), and the substances (one row per sample and chemical).
The contract with the data science project `pfas_trace`, which joins them on `location_id`, `facility_id` and
`sample_id`.

Every table exists twice: `<table>` holds the current publication, `<table>_history` every publication,
partitioned by `publication_date`. A model trained on a publication can read it again from the history.
"""
from collections.abc import Sequence
from typing import Any

import pandas as pd

from pfas_import.domain.errors import EmptyFeatureTable
from pfas_import.domain.features import PUBLICATION_DATE_COLUMN
from pfas_import.domain.sql_dialect import Dialect
from pfas_import.storage.base import NO_LAYOUT, FeatureStore, Layout

FEATURE_TABLE: str = "pfas_features"
FACILITY_TOKENS_TABLE: str = "pfas_facility_tokens"
FACILITIES_TABLE: str = "pfas_facilities"
LOCATIONS_TABLE: str = "pfas_locations"
SUBSTANCES_TABLE: str = "pfas_substances"
HISTORY_SUFFIX: str = "_history"

# From the expected queries (README, "Partitioning and clustering"): features are filtered by year and matrix
# and joined to the tokens on location_id; the tokens are too small to partition and have no time column.
# The dimensions are small enough to read whole. The substances (~19 million rows) are read per sample.
LAYOUTS: dict[str, Layout] = {
    FEATURE_TABLE: Layout(partition_by="date", partition_unit="YEAR", cluster_by=("matrix", "location_id")),
    FACILITY_TOKENS_TABLE: Layout(cluster_by=("location_id",)),
    SUBSTANCES_TABLE: Layout(cluster_by=("sample_id",)),
}


class FeatureRepository:
    def __init__(self, store: FeatureStore, table: str = FEATURE_TABLE):
        self.store = store
        self.table = table
        self.layout = LAYOUTS.get(table, NO_LAYOUT)
        # A day per publication, read one at a time; clustered like the current table.
        self.history_layout = Layout(partition_by=PUBLICATION_DATE_COLUMN, cluster_by=self.layout.cluster_by)

    @property
    def dialect(self) -> Dialect:
        return self.store.dialect

    @property
    def name(self) -> str:
        return self.store.describe(self.table)

    @property
    def table_sql(self) -> str:
        return self.store.table_sql(self.table)

    def columns(self) -> list[str]:
        return self.store.columns(self.table)

    def query(self, sql: str) -> list[Sequence[Any]]:
        return self.store.query(sql)

    def history(self) -> FeatureRepository:
        """The table with every publication."""
        return FeatureRepository(self.store, self.table + HISTORY_SUFFIX)

    def publish(self, df: pd.DataFrame) -> None:
        """Add `df` to the history (replacing the same publication_date, e.g. a forced rerun the same day),
        then replace the current table with it."""
        if df.empty:
            raise EmptyFeatureTable(f"DataFrame for {self.table} is empty; refusing to replace current data.")
        dates = df[PUBLICATION_DATE_COLUMN].unique()
        if len(dates) != 1:
            raise ValueError(f"{self.table}: one publication_date expected, got {sorted(map(str, dates))}")

        self.store.replace_partition(
            self.table + HISTORY_SUFFIX, df, PUBLICATION_DATE_COLUMN, dates[0], self.history_layout
        )
        self.store.replace(self.table, df, self.layout)
