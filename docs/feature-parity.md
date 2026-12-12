# Feature extraction for hslu-datascience-project

Since 2026-11-20 this pipeline is the only feature extractor. The data science project
([`D4rkMindz/pfas-trace`](https://github.com/D4rkMindz/pfas-trace), package `pfas_trace`) has no transform of its own any more:

- `FEATURE_STORAGE=bigquery`: it reads the published tables `pfas_import.pfas_features` and
  `pfas_import.pfas_facility_tokens` (the current publication). To train on an earlier publication again, it
  reads the same rows from `pfas_features_history` and `pfas_facility_tokens_history` with
  `WHERE publication_date = '<date>'`.
- `FEATURE_STORAGE=parquet`: it reads the import files of this pipeline. `make features` in `pfas_trace` runs
  `pfas_import transform` with the local object store and copies `last_import.parquet` to
  `data/features.parquet` and `last_facility_tokens.parquet` to `data/facility_tokens.parquet`.

Both paths get the output of `domain/features.transform_all`, so there is nothing left to keep in sync.
The earlier differences (missing measurement columns, the mainland France filter, shortened tier-2
prefixes) are resolved by that: `pfas_trace` gets them from here.

## pfas_features

One row per measurement in mainland France (incl. Corsica).

| Column | Type | Meaning |
|---|---|---|
| `publication_date` | date | the publication the row belongs to: the day of its transform run (UTC), the same in every row and table of one publication |
| `date`, `lat`, `lon`, `name`, `city`, `pfas_sum`, `matrix`, `unit`, `type`, `sector`, `dataset_name` | | measurement columns of the source |
| `year` | integer | year of the measurement, taken from the source column `year` (equals the year of `date`) |
| `sample_id` | integer | the row number of the measurement in the raw file (0-based, counted over the whole file before any filtering): unique within a publication, the join key to `pfas_substances` |
| `n_substances` | integer, nullable | substances the sample lists, detected or below the detection limit; NULL for datasets in which fewer than 90% of samples list a non-detect, because there the list may hold only detected substances |
| `month` | integer | month of `date`, 1-12 |
| `location_id` | integer | dense rank 0..n-1 of the sorted unique (`lat`, `lon`); the join key to `pfas_locations` and `pfas_facility_tokens` |
| `<prefix>_distance_min` | float | distance in km to the nearest source of the group |
| `<prefix>_count_0_1km`, `_count_1_2km`, `_count_2_5km`, `_count_5_25km`, `_count_25_50km` | integer | sources of the group in each band |
| `<prefix>_density_2km` | float | Σ exp(−d / 2 km) over the sources of the group within 10 km, d in km; 0 without one |

Prefixes: the tier-1 categories `producer`, `user`, `presumptive`, and one tier-2 prefix per presumptive
sector (falling back to the type). The tier-2 prefixes come from the data: when the source adds, renames or
removes a sector, the next publication has seven columns more or fewer. `verify` reports that as a warning
(`publications: feature columns equal the previous publication`); `pfas_trace` reads the columns
dynamically. In the history table the columns of all publications exist; the ones a publication doesn't
have are NULL in its rows.

`location_id` and `facility_id` values can change when new locations or facilities appear in the source, so
always join tables of the same publication (current with current, or on `publication_date` in the history).

## pfas_facility_tokens

One row per (`location_id`, `rank`): the 32 nearest facilities of a measurement location that lie within
100 km. Locations without a facility in that range have no rows (77 of 38,924 locations on the
2026-10-01 snapshot).

| Column | Type | Meaning |
|---|---|---|
| `publication_date` | date | as in `pfas_features` |
| `location_id` | integer | location in `pfas_locations` and `pfas_features` |
| `rank` | integer | 1 = nearest, consecutive, sorted by distance |
| `source_group` | string | `producer`, `user` or the tier-2 prefix of a presumptive facility (same vocabulary as the feature prefixes, without the aggregate `presumptive`) |
| `category` | string | source category: `PFAS production facility`, `Known PFAS user`, `Presumptive` |
| `type` | string | source facility type, e.g. `Industrial site`, `Airport`, `Military site` |
| `distance_km` | float | haversine distance in km, 0..100 |
| `bearing_sin`, `bearing_cos` | float | initial bearing from the measurement location to the facility, clockwise from north |
| `facility_id` | integer | the facility in `pfas_facilities`; `source_group`, `category` and `type` repeat its values |

## pfas_facilities

One row per PFAS source facility with valid coordinates in mainland France (the same filter as the
features), written to `last_facilities.parquet`.

| Column | Type | Meaning |
|---|---|---|
| `publication_date` | date | as in `pfas_features` |
| `facility_id` | integer | dense 0..n-1 in the sort order (`lat`, `lon`, `source_group`, `category`, `type`) |
| `lat`, `lon` | float | coordinates |
| `source_group` | string | `producer`, `user` or the tier-2 prefix; NULL for a presumptive facility without sector and type |
| `category` | string | `PFAS production facility`, `Known PFAS user`, `Presumptive` |
| `type`, `sector` | string | source columns, stripped |
| `name`, `city` | string | source columns, nullable |

## pfas_locations

One row per measurement location (`location_id`), written to `last_locations.parquet`: `publication_date`,
`location_id`, `lat`, `lon` and every `<prefix>_distance_min` and `<prefix>_count_*` column of
`pfas_features`, with the same values. The proximity features depend on the place only, so they are
attributes of the location; `pfas_features` repeats them on every measurement for the model.

## pfas_substances

One row per (`sample_id`, `substance`) that the lab of a measurement analysed, written to
`last_substances.parquet`, so a model can learn each chemical separately. Only samples that are rows of
`pfas_features` appear. It is built from the `pfas_values` list of the raw file in a second pass over it
(the parsed rows would not fit next to the first pass in the memory of a pipeline step).

| Column | Type | Meaning |
|---|---|---|
| `publication_date` | date | as in `pfas_features` |
| `sample_id` | integer | the measurement in `pfas_features` |
| `substance` | string | the substance name of the source, e.g. `PFOS` |
| `value` | float | the detected value in the unit of the measurement; 0 when the substance was not detected |
| `detected` | boolean | the list gives a numeric value above 0 without `less_than` |

Several entries of one substance in a sample (isomers) are one row: `value` is the sum of the detected values,
`detected` is true if any entry was. Invalid or missing `pfas_values` and entries without a substance name
give no rows. The sum of `value` over a sample is `pfas_sum` (the source's own total) in most samples.

## pfas_publications

One row per publication: `publication_date`, `source_sha256` and `source_key` (the raw file it was made from),
`feature_columns` (the columns of `pfas_features`, comma-separated) and `published_at`.

## History

Every table above except `pfas_publications` also exists as `<table>_history` with the rows of every
publication, partitioned by `publication_date`. A publication of the same day replaces the earlier one.

`pfas_import verify` checks all tables: reconciliation of each current table and of its publication in the
history against the import files, the value rules, `year` = year of `date`, unique and consecutive ranks
sorted by distance, unique `facility_id` and `location_id` in the dimensions, that every token
`location_id` exists in `pfas_features`, every token `facility_id` in `pfas_facilities`, every feature
`location_id` in `pfas_locations`, every substance `sample_id` in `pfas_features`, and that the publication is recorded in `pfas_publications`.
