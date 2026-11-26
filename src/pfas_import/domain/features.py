"""Implements the whole data transformation process.

`transform_all` builds the two published tables from the raw dataset:

- `features` (pfas_features): one row per measurement with the nearest-source distances and band counts
  per source group, plus `year` and `location_id`
- `facility_tokens` (pfas_facility_tokens): one row per (location, rank) for the K_FACILITIES nearest
  facilities within MAX_FACILITY_KM, the input of the facility transformer in `pfas_trace`

`transform` returns only the features, for callers that need just that table.
"""
import logging
import re
from dataclasses import dataclass, field
from typing import Literal

import numpy as np
import pandas as pd
from sklearn.neighbors import BallTree

from pfas_import.domain.errors import EmptySourceGroupPrefix, SourceGroupCollision

logger = logging.getLogger(__name__)

EARTH_RADIUS_KM: float = 6371.0088
BATCH_SIZE: int = 10_000
COUNT_BANDS_KM: tuple[tuple[float, float], ...] = (
    (0.0, 5.0),
    (5.0, 25.0),
    (25.0, 50.0),
)
# Mainland France including Corsica. Drops the overseas departments (Guadeloupe, Martinique,
# French Guiana, Réunion, Mayotte) and a few mainland records with broken coordinates.
MAINLAND_FRANCE_LAT: tuple[float, float] = (41.3, 51.1)
MAINLAND_FRANCE_LON: tuple[float, float] = (-5.2, 9.6)
# PostgreSQL's identifier limit minus the longest feature suffix (`_count_25_50km`).
POSTGRES_MAX_IDENTIFIER_LENGTH: int = 63
MAX_PREFIX_LENGTH: int = POSTGRES_MAX_IDENTIFIER_LENGTH - max(
    len(f"_count_{lower:g}_{upper:g}km") for lower, upper in COUNT_BANDS_KM
)
NOT_ELSEWHERE_CLASSIFIED: str = "_n_e_c"
MEASUREMENT_COLUMNS: list[str] = [
    "date", "year", "lat", "lon", "name", "city", "pfas_sum", "matrix", "unit", "type", "sector",
]
LOCATION_ID_COLUMN: str = "location_id"

# Facility tokens: the K nearest facilities of a measurement location, up to MAX_FACILITY_KM away.
# With K=32 the median location keeps all facilities within 50 km (median count 17, p90 51).
K_FACILITIES: int = 32
MAX_FACILITY_KM: float = 100.0
PRODUCER_CATEGORY: str = "PFAS production facility"
USER_CATEGORY: str = "Known PFAS user"
PRESUMPTIVE_CATEGORY: str = "Presumptive"
# Token groups of the tier-1 categories; presumptive facilities use their tier-2 prefix.
TIER1_GROUPS: dict[str, str] = {PRODUCER_CATEGORY: "producer", USER_CATEGORY: "user"}
FACILITY_TOKEN_COLUMNS: list[str] = [
    LOCATION_ID_COLUMN, "rank", "source_group", "category", "type",
    "distance_km", "bearing_sin", "bearing_cos", "facility_id",
]


@dataclass(frozen=True)
class TransformOutput:
    """The tables of one transform run; features and tokens share `location_id`, tokens and facilities `facility_id`."""

    features: pd.DataFrame
    facility_tokens: pd.DataFrame
    facilities: pd.DataFrame


def _filter_france(df: pd.DataFrame) -> pd.DataFrame:
    """Keep the records of France. Runs before `transform`, like the France filter in `pfas_trace`."""
    return df.query('country=="France"')


def _filter_mainland_france(df: pd.DataFrame) -> pd.DataFrame:
    df = _filter_france(df)
    """Keep measurements and sources inside mainland France (incl. Corsica)."""
    lat: pd.Series = pd.to_numeric(df["lat"], errors="coerce")
    lon: pd.Series = pd.to_numeric(df["lon"], errors="coerce")
    inside: pd.Series = lat.between(*MAINLAND_FRANCE_LAT) & lon.between(*MAINLAND_FRANCE_LON)

    logger.info("Mainland France filter: keeping %s of %s records", int(inside.sum()), len(df))
    return df.loc[inside]


def _clean_invalid_records(df: pd.DataFrame) -> pd.DataFrame:
    """Remove records without coordinates or measurement dates."""
    return df.dropna(subset=["lat", "lon", "date"]).copy()


def _normalize_feature_name(value: str) -> str:
    """Convert a source-group name into a readable column-name prefix.

    PostgreSQL silently cuts identifiers to 63 characters, so a prefix that is too long for its
    longest column (`<prefix>_count_25_50km`) is shortened: first the "not elsewhere classified"
    suffix `_n_e_c` is dropped, then it is cut to the maximum length.
    """
    normalized: str = value.lower()
    normalized = re.sub(r"[^a-z0-9]+", "_", normalized)
    normalized = normalized.strip("_")

    if len(normalized) > MAX_PREFIX_LENGTH:
        normalized = normalized.removesuffix(NOT_ELSEWHERE_CLASSIFIED)
        normalized = normalized[:MAX_PREFIX_LENGTH].rstrip("_")

    return normalized


def _get_measurement_coordinates(
    feature_df: pd.DataFrame,
) -> tuple[np.ndarray, np.ndarray]:
    """Return valid measurement indices and coordinates in radians."""

    coordinates: pd.DataFrame = feature_df[
        ["lat", "lon"]
    ].apply(pd.to_numeric, errors="coerce")

    valid_measurements: np.ndarray = (
        coordinates.notna().all(axis=1)
        & coordinates["lat"].between(-90, 90)
        & coordinates["lon"].between(-180, 180)
    ).to_numpy()

    measurement_coords: np.ndarray = np.radians(
        coordinates.to_numpy(dtype=np.float64)
    )

    return valid_measurements, measurement_coords


def _presumptive_with_groups(df: pd.DataFrame, keep_ungrouped: bool = False) -> pd.DataFrame:
    """Presumptive sources with their tier-2 source group in `_source_group`; rows without one are dropped."""
    presumptive_df: pd.DataFrame = df.loc[
        df["category"] == PRESUMPTIVE_CATEGORY
    ].copy()

    # Use sector when available; otherwise fall back to type.
    sectors: pd.Series = (
        presumptive_df["sector"]
        .astype("string")
        .str.strip()
    )
    sectors = sectors.mask(sectors == "", pd.NA)

    source_types: pd.Series = (
        presumptive_df["type"]
        .astype("string")
        .str.strip()
    )
    source_types = source_types.mask(source_types == "", pd.NA)

    presumptive_df["_source_group"] = sectors.fillna(source_types)

    if keep_ungrouped:
        return presumptive_df
    return presumptive_df.loc[
        presumptive_df["_source_group"].notna()
    ]


def _tier2_prefixes(presumptive_df: pd.DataFrame) -> dict[str, str]:
    """Map every tier-2 column prefix to its source group; fail on empty prefixes and collisions."""
    group_names: dict[str, str] = {}

    for source_group in sorted(
        presumptive_df["_source_group"].unique().tolist()
    ):
        prefix: str = _normalize_feature_name(str(source_group))

        if not prefix:
            raise EmptySourceGroupPrefix(
                f"Source group {source_group!r} produces an empty prefix."
            )

        if prefix in group_names and group_names[prefix] != source_group:
            raise SourceGroupCollision(
                "Source-group naming collision: "
                f"{group_names[prefix]!r} and {source_group!r} "
                f"both normalize to {prefix!r}."
            )

        group_names[prefix] = str(source_group)

    return group_names


def _compress_dataframe(df : pd.DataFrame) -> pd.DataFrame:
    """Reduces size of dataframe by downcasting numerical columns.

    Args:
        df (pd.DataFrame): DataFrame to compress.

    Returns:
        pd.DataFrame: Compressed DataFrame.
    """
    def _human_readable_size(num_bytes: int) -> str:
        for unit in ['B', 'KB', 'MB', 'GB']:
            if num_bytes < 1024:
                return f"{num_bytes:.2f} {unit}"
            num_bytes //= 1024
        return f"{num_bytes:.2f} TB"

    in_bytes = df.memory_usage(index=True, deep=True).sum()
    logger.info("unoptimized dataframe size: %s",_human_readable_size(int(in_bytes)))

    downcast_types: list[Literal["float", "integer"]] = ["float", "integer"]

    for downcast_type in downcast_types:
        cols: list[str] = list(df.select_dtypes(include=downcast_type).columns)

        for col in cols:
            df[col] = pd.to_numeric(df[col], downcast=downcast_type)

    out_bytes = df.memory_usage(index=True, deep=True).sum()
    reduction_pct = 0.0
    if in_bytes:
        reduction_pct = (1 - (out_bytes / in_bytes)) * 100

    logger.info("optimized dataframe size: %s (-%.2f%%)",
                _human_readable_size(int(out_bytes)),reduction_pct)

    return df


def _add_location_ids(feature_df: pd.DataFrame) -> None:
    """Number the unique (lat, lon) of the measurements 0..n-1 in sorted order (dense rank)."""
    feature_df[LOCATION_ID_COLUMN] = (
        feature_df.groupby(["lat", "lon"], sort=True).ngroup().astype(np.int64)
    )


def facilities_table(mainland_df: pd.DataFrame) -> pd.DataFrame:
    """The pfas_facilities table: every facility with valid coordinates, `facility_id` = row number."""
    df = mainland_df
    tier1 = df.loc[df["category"].isin(list(TIER1_GROUPS))].copy()
    tier1["source_group"] = tier1["category"].map(TIER1_GROUPS)

    # Presumptive facilities without sector and type stay (source_group NA): they count in `presumptive_*`.
    presumptive = _presumptive_with_groups(df, keep_ungrouped=True)
    prefix_of = {group: prefix for prefix, group in _tier2_prefixes(presumptive.dropna(subset=["_source_group"])).items()}
    presumptive["source_group"] = presumptive["_source_group"].map(
        lambda group: prefix_of.get(str(group)) if pd.notna(group) else pd.NA
    )

    facilities = pd.concat([tier1, presumptive], ignore_index=True)
    facilities["lat"] = pd.to_numeric(facilities["lat"], errors="coerce")
    facilities["lon"] = pd.to_numeric(facilities["lon"], errors="coerce")
    valid = (
        facilities["lat"].between(-90, 90)
        & facilities["lon"].between(-180, 180)
    )
    columns = ["lat", "lon", "source_group", "category", "type", "sector", "name", "city"]
    facilities = facilities.loc[valid, columns].copy()
    for column in ("type", "sector", "name", "city"):
        facilities[column] = facilities[column].astype("string").str.strip()
    # Sorted so that ties in distance always resolve to the same facility order.
    facilities = facilities.sort_values(
        ["lat", "lon", "source_group", "category", "type"], kind="mergesort"
    ).reset_index(drop=True)
    facilities.insert(0, "facility_id", np.arange(len(facilities), dtype=np.int64))
    return facilities


def _feature_columns(prefix: str) -> list[str]:
    return [f"{prefix}_distance_min"] + [f"{prefix}_count_{lo:g}_{hi:g}km" for lo, hi in COUNT_BANDS_KM]


def _tree(facilities: pd.DataFrame) -> BallTree | None:
    if facilities.empty:
        return None
    return BallTree(np.radians(facilities[["lat", "lon"]].to_numpy(dtype=np.float64)), metric="haversine")


@dataclass(frozen=True)
class FacilityIndex:
    """BallTrees over the pfas_facilities table: the one place that turns points into features and tokens."""

    facilities: pd.DataFrame
    _trees: dict[str, BallTree | None] = field(repr=False, compare=False)
    _all_tree: BallTree | None = field(repr=False, compare=False)

    @classmethod
    def build(cls, facilities: pd.DataFrame) -> FacilityIndex:
        group = facilities["source_group"]
        all_presumptive = facilities.loc[facilities["category"] == PRESUMPTIVE_CATEGORY]
        presumptive = all_presumptive.loc[all_presumptive["source_group"].notna()]
        trees: dict[str, BallTree | None] = {
            "producer": _tree(facilities.loc[group == "producer"]),
            "user": _tree(facilities.loc[group == "user"]),
            "presumptive": _tree(all_presumptive),
        }
        # Tier-2 columns follow the sorted source-group names, as before; a group is its sector, else its type.
        names = presumptive["sector"].fillna(presumptive["type"].mask(presumptive["type"] == "", pd.NA))
        by_prefix = dict(zip(presumptive["source_group"], names))
        for prefix in sorted(by_prefix, key=lambda p: str(by_prefix[p])):
            trees[prefix] = _tree(presumptive.loc[presumptive["source_group"] == prefix])
        return cls(facilities=facilities, _trees=trees, _all_tree=_tree(facilities.loc[group.notna()]))

    def features(self, points: pd.DataFrame) -> pd.DataFrame:
        """Nearest-source distance and band counts per source group, one row per point (same index)."""
        valid, coords = _get_measurement_coordinates(points)
        positions = np.flatnonzero(valid)
        columns: dict[str, np.ndarray] = {}
        for prefix, tree in self._trees.items():
            for column in _feature_columns(prefix):
                columns[column] = np.full(len(points), np.nan)
            for start in range(0, len(positions), BATCH_SIZE):
                rows = positions[start:start + BATCH_SIZE]
                batch = coords[rows]
                if tree is None:
                    for lo, hi in COUNT_BANDS_KM:
                        columns[f"{prefix}_count_{lo:g}_{hi:g}km"][rows] = 0
                    continue
                columns[f"{prefix}_distance_min"][rows] = tree.query(batch, k=1)[0][:, 0] * EARTH_RADIUS_KM
                # Cumulative counts within each upper bound, then differences give the disjoint bands.
                cumulative = {
                    hi: np.asarray(
                        tree.query_radius(batch, r=hi / EARTH_RADIUS_KM, count_only=True), dtype=np.int64
                    )
                    for _, hi in COUNT_BANDS_KM
                }
                for i, (lo, hi) in enumerate(COUNT_BANDS_KM):
                    columns[f"{prefix}_count_{lo:g}_{hi:g}km"][rows] = cumulative[hi] - (cumulative[lo] if i else 0)
        return pd.DataFrame(columns, index=points.index)

    def tokens(self, points: pd.DataFrame, location_ids: np.ndarray) -> pd.DataFrame:
        """Long table of the K_FACILITIES nearest facilities within MAX_FACILITY_KM per point.

        One row per (location_id, rank), rank 1 = nearest; points without a facility in range have no rows.
        """
        empty = pd.DataFrame({column: pd.Series(dtype=dtype) for column, dtype in (
            (LOCATION_ID_COLUMN, "int64"), ("rank", "int64"), ("source_group", "string"),
            ("category", "string"), ("type", "string"), ("distance_km", "float64"),
            ("bearing_sin", "float64"), ("bearing_cos", "float64"), ("facility_id", "int64"),
        )})
        if self._all_tree is None or points.empty:
            return empty

        facilities = self.facilities.loc[self.facilities["source_group"].notna()].reset_index(drop=True)
        facility_rad = np.radians(facilities[["lat", "lon"]].to_numpy(dtype=np.float64))
        point_rad = np.radians(points[["lat", "lon"]].to_numpy(dtype=np.float64))
        k = min(K_FACILITIES, len(facilities))

        parts: list[pd.DataFrame] = []
        for start in range(0, len(points), BATCH_SIZE):
            batch = point_rad[start:start + BATCH_SIZE]
            distances_rad, indices = self._all_tree.query(batch, k=k)
            distances_km = distances_rad * EARTH_RADIUS_KM

            rows, slots = np.nonzero(distances_km <= MAX_FACILITY_KM)
            facility_index = indices[rows, slots]
            bearings = _bearings(batch[rows], facility_rad[facility_index])

            chosen = facilities.iloc[facility_index]
            parts.append(pd.DataFrame({
                LOCATION_ID_COLUMN: location_ids[start:start + BATCH_SIZE][rows],
                "rank": slots + 1,
                "source_group": chosen["source_group"].to_numpy(),
                "category": chosen["category"].to_numpy(),
                "type": chosen["type"].to_numpy(),
                "distance_km": distances_km[rows, slots],
                "bearing_sin": np.sin(bearings),
                "bearing_cos": np.cos(bearings),
                "facility_id": chosen["facility_id"].to_numpy(),
            }))

        tokens = pd.concat(parts, ignore_index=True) if parts else empty
        for column in ("source_group", "category", "type"):
            tokens[column] = tokens[column].astype("string")
        return tokens[FACILITY_TOKEN_COLUMNS]


def _bearings(from_rad: np.ndarray, to_rad: np.ndarray) -> np.ndarray:
    """Initial great-circle bearing (radians, clockwise from north) from each `from` point to each `to` point.

    Both arrays hold (lat, lon) in radians on the last axis and broadcast against each other.
    """
    lat1, lon1 = from_rad[..., 0], from_rad[..., 1]
    lat2, lon2 = to_rad[..., 0], to_rad[..., 1]
    d_lon = lon2 - lon1
    return np.arctan2(
        np.sin(d_lon) * np.cos(lat2),
        np.cos(lat1) * np.sin(lat2) - np.sin(lat1) * np.cos(lat2) * np.cos(d_lon),
    )


def transform_all(df: pd.DataFrame) -> TransformOutput:
    """Extract the feature table and the facility tokens from the raw dataset."""
    mainland_df = _filter_mainland_france(df)

    logger.info("Building the facility index and extracting features...")
    facilities = facilities_table(mainland_df)
    index = FacilityIndex.build(facilities)
    measurements = _clean_invalid_records(mainland_df)
    feature_df: pd.DataFrame = (
        measurements.loc[measurements["category"] == "Measurement", MEASUREMENT_COLUMNS]
        .copy()
        .reset_index(drop=True)
    )
    feature_df = pd.concat([feature_df, index.features(feature_df)], axis=1)

    logger.info("Converting to datetime and adding year and location ids...")
    feature_df["date"] = pd.to_datetime(feature_df["date"])
    feature_df["year"] = pd.to_numeric(feature_df["year"], errors="coerce").astype("Int64")
    _add_location_ids(feature_df)

    logger.info("Starting facility token extraction...")
    locations = (
        feature_df[[LOCATION_ID_COLUMN, "lat", "lon"]]
        .drop_duplicates(LOCATION_ID_COLUMN)
        .sort_values(LOCATION_ID_COLUMN)
    )
    tokens_df = index.tokens(locations, locations[LOCATION_ID_COLUMN].to_numpy())
    logger.info(
        "Facility tokens: %s rows for %s of %s locations",
        len(tokens_df), tokens_df[LOCATION_ID_COLUMN].nunique(), feature_df[LOCATION_ID_COLUMN].nunique(),
    )

    logger.info("Compressing dataframes...")
    feature_df = _compress_dataframe(feature_df)
    tokens_df = _compress_dataframe(tokens_df)

    return TransformOutput(features=feature_df, facility_tokens=tokens_df, facilities=facilities)


def transform(df: pd.DataFrame) -> pd.DataFrame:
    """Extract TierA and TierB features from the raw dataset (the `features` of `transform_all`)."""
    return transform_all(df).features
