"""`FacilityIndex` gives a point the same features and tokens that `transform_all` gives a measurement."""
import datetime as dt
import time

import numpy as np
import pandas as pd
from test_facility_tokens import PRESUMPTIVE, PRODUCER, USER, facility, measurement, raw

from pfas_import.domain.features import (
    LOCATION_ID_COLUMN,
    PUBLICATION_DATE_COLUMN,
    FacilityIndex,
    facilities_table,
    transform_all,
)

FACILITY_COLUMNS = ["facility_id", "lat", "lon", "source_group", "category", "type", "sector", "name", "city"]


def dataset() -> pd.DataFrame:
    rng = np.random.default_rng(0)
    records = [measurement(48.0 + rng.random(), 2.0 + rng.random(), date="2023-01-01") for _ in range(15)]
    for i in range(40):
        lat, lon = 48.0 + rng.random(), 2.0 + rng.random()
        records.append(facility([PRODUCER, USER, PRESUMPTIVE][i % 3], lat, lon, type=f"t{i % 4}",
                                sector=f"Sector {i % 5}" if i % 3 == 2 else None))
    return raw(*records)


def test_features_and_tokens_match_transform_all():
    raw_df = dataset()
    out = transform_all(raw_df)
    # The output coordinates are downcast to float32, so query with the full-precision ones.
    points = raw_df.loc[raw_df["category"] == "Measurement", ["lat", "lon"]].reset_index(drop=True)
    locations = points.assign(**{LOCATION_ID_COLUMN: out.features[LOCATION_ID_COLUMN]}).drop_duplicates(LOCATION_ID_COLUMN)
    locations = locations.sort_values(LOCATION_ID_COLUMN)
    index = FacilityIndex.build(out.facilities)

    features = index.features(points)
    pd.testing.assert_frame_equal(features, out.features[list(features.columns)], check_dtype=False, rtol=1e-5)
    pd.testing.assert_frame_equal(
        index.tokens(locations, locations[LOCATION_ID_COLUMN].to_numpy()).reset_index(drop=True),
        out.facility_tokens.drop(columns=PUBLICATION_DATE_COLUMN), check_dtype=False, rtol=1e-5,
    )


def test_facilities_table_columns_and_dense_ids():
    table = facilities_table(dataset().query('category != "Measurement"'))
    assert list(table.columns) == FACILITY_COLUMNS
    assert table["facility_id"].tolist() == list(range(len(table)))


def test_token_facility_ids_point_at_matching_facility():
    out = transform_all(dataset())
    joined = out.facility_tokens.merge(out.facilities, on="facility_id", suffixes=("", "_f"))
    assert len(joined) == len(out.facility_tokens) > 0
    for column in ("source_group", "category", "type"):
        assert (joined[column] == joined[f"{column}_f"]).all()


def test_single_point_query_is_fast():
    out = transform_all(dataset())
    index = FacilityIndex.build(out.facilities)
    point = pd.DataFrame({"lat": [48.5], "lon": [2.5]})
    times = []
    for _ in range(20):
        start = time.perf_counter()
        index.features(point)
        index.tokens(point, np.array([0]))
        times.append(time.perf_counter() - start)
    # Loose on purpose: a shared CI runner measured 8.5 ms where a laptop stays under 5 ms.
    assert sorted(times)[10] < 0.05


def test_features_match_the_pre_facility_index_implementation():
    """Same features as main before the merge with FacilityIndex (5d03396), whose 0-5 km band the 0-1, 1-2 and
    2-5 km bands split; presumptive facilities without sector and type still count in `presumptive_*` (and only
    there)."""
    import importlib.util
    from pathlib import Path

    # A copy of features.py at 5d03396: CI clones without history, so `git show` cannot read it there.
    old_file = Path(__file__).parent / "fixtures" / "features_5d03396.py"
    spec = importlib.util.spec_from_file_location("old_features", old_file)
    old = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(old)

    raw_df = pd.concat(
        [dataset(), raw(facility(PRESUMPTIVE, 48.5, 2.5, type=None, sector=None))], ignore_index=True
    )
    day = dt.date(2026, 1, 1)
    new_out = transform_all(raw_df, day)
    old_features = old.transform_all(raw_df, day).features
    new_features = new_out.features.copy()
    for prefix in (c.removesuffix("_count_0_5km") for c in old_features if c.endswith("_count_0_5km")):
        fine = [f"{prefix}_count_{band}km" for band in ("0_1", "1_2", "2_5")]
        new_features[f"{prefix}_count_0_5km"] = new_features[fine].sum(axis=1)
    pd.testing.assert_frame_equal(new_features[old_features.columns], old_features, check_dtype=False)
    assert new_out.facilities["source_group"].isna().sum() == 1
    assert new_out.facilities["facility_id"].tolist() == list(range(len(new_out.facilities)))
    assert new_out.facility_tokens["facility_id"].isin(
        new_out.facilities.dropna(subset=["source_group"])["facility_id"]
    ).all()


def test_fine_bands_and_density():
    """Producers 0.5, 1.5, 3 and 20 km north of the measurement: one per band, the 20 km one beyond the density."""
    lat, lon = 48.0, 2.0
    km = 180 / (np.pi * 6371.0088)  # degrees of latitude per km on the haversine sphere
    distances = (0.5, 1.5, 3.0, 20.0)
    out = transform_all(raw(measurement(lat, lon), *(facility(PRODUCER, lat + d * km, lon) for d in distances)))

    row = out.features.iloc[0]
    bands = ("0_1", "1_2", "2_5", "5_25", "25_50")
    assert [row[f"producer_count_{band}km"] for band in bands] == [1, 1, 1, 1, 0]
    assert np.isclose(row["producer_density_2km"], sum(np.exp(-d / 2) for d in distances[:3]), rtol=1e-5)
    assert (row["user_density_2km"], row["presumptive_density_2km"]) == (0, 0)
