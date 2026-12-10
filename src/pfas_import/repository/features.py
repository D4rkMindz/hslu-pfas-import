"""The published tables, in the feature store TARGET selects: the feature table and the facility tokens.
Both are the contract with the data science project `pfas_trace`, which joins them on `location_id`."""
from collections.abc import Sequence
from typing import Any

import pandas as pd

from pfas_import.domain.errors import EmptyFeatureTable
from pfas_import.domain.sql_dialect import Dialect
from pfas_import.storage.base import NO_LAYOUT, FeatureStore, Layout

FEATURE_TABLE: str = "pfas_features"
FACILITY_TOKENS_TABLE: str = "pfas_facility_tokens"

# From the expected queries (README, "Partitioning and clustering"): features are filtered by year and matrix
# and joined to the tokens on location_id; the tokens are too small to partition and have no time column.
LAYOUTS: dict[str, Layout] = {
    FEATURE_TABLE: Layout(partition_by_year="date", cluster_by=("matrix", "location_id")),
    FACILITY_TOKENS_TABLE: Layout(cluster_by=("location_id",)),
}


class FeatureRepository:
    def __init__(self, store: FeatureStore, table: str = FEATURE_TABLE):
        self.store = store
        self.table = table
        self.layout = LAYOUTS.get(table, NO_LAYOUT)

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

    def replace(self, df: pd.DataFrame) -> None:
        if df.empty:
            raise EmptyFeatureTable(f"DataFrame for {self.table} is empty; refusing to replace current data.")
        self.store.replace(self.table, df, self.layout)
