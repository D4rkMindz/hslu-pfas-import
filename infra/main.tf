locals {
  services = toset([
    "bigquery.googleapis.com",
    "storage.googleapis.com",
    # needed to manage the service account and its project roles below
    "iam.googleapis.com",
    "cloudresourcemanager.googleapis.com",
  ])
}

resource "google_project_service" "services" {
  for_each = local.services
  service  = each.value

  # On destroy, only forget the API instead of disabling it for the whole project.
  deletion_policy = "ABANDON"
}

# The warehouse dataset. Its tables (features and ingestion state) stay with the pipeline code
# (pfas_import.storage.bigquery), which replaces them on every `pfas_import load` with TARGET=cloud.
resource "google_bigquery_dataset" "pfas_import" {
  dataset_id = var.dataset_id
  location   = var.location

  # The tables are reproducible from the source, so `make tf-destroy` may delete them (after confirmation).
  delete_contents_on_destroy = true

  depends_on = [google_project_service.services]
}

# The identity the pipeline runs as in the Kestra tasks. Its key and HMAC key are created with gcloud by
# `make setup`, not here: Terraform would keep the secrets in its state.
resource "google_service_account" "pipeline" {
  account_id   = "pfas-import-pipeline"
  display_name = "PFAS import pipeline"

  depends_on = [google_project_service.services]
}

# Least privilege: write access to this dataset only, not to every dataset in the project.
resource "google_bigquery_dataset_iam_member" "pipeline" {
  dataset_id = google_bigquery_dataset.pfas_import.dataset_id
  role       = "roles/bigquery.dataEditor" # read and write the feature, token and ingestion state tables
  member     = google_service_account.pipeline.member
}

# Jobs are project resources, so this role can't be granted on the dataset.
resource "google_project_iam_member" "pipeline" {
  for_each = toset([
    "roles/bigquery.jobUser", # run load jobs and queries
  ])
  project = var.project_id
  role    = each.value
  member  = google_service_account.pipeline.member
}

# Datasets of the UI (predictions) and its dev copy. The predictor rebuilds them, so they may be removed with the rest.
resource "google_bigquery_dataset" "pfas_trace" {
  for_each   = toset(["pfas_trace", "pfas_trace_dev"])
  dataset_id = each.value
  location   = var.location

  delete_contents_on_destroy = true

  depends_on = [google_project_service.services]
}

# Read-only identity of the UI API. Its key is created with `make sa-keys`, not here, so it stays out of the state.
resource "google_service_account" "ui_reader" {
  account_id   = "pfas-ui-reader"
  display_name = "PFAS UI reader"

  depends_on = [google_project_service.services]
}

# Identity of the predictor: reads the features, writes the predictions.
resource "google_service_account" "predictor" {
  account_id   = "pfas-predictor"
  display_name = "PFAS predictor"

  depends_on = [google_project_service.services]
}

resource "google_project_iam_member" "ui_reader" {
  for_each = toset(["roles/bigquery.readSessionUser", "roles/bigquery.jobUser"])
  project  = var.project_id
  role     = each.value
  member   = google_service_account.ui_reader.member
}

resource "google_project_iam_member" "predictor" {
  for_each = toset(["roles/bigquery.readSessionUser", "roles/bigquery.jobUser"])
  project  = var.project_id
  role     = each.value
  member   = google_service_account.predictor.member
}

resource "google_bigquery_dataset_iam_member" "ui_reader_import" {
  dataset_id = google_bigquery_dataset.pfas_import.dataset_id
  role       = "roles/bigquery.dataViewer"
  member     = google_service_account.ui_reader.member
}

resource "google_bigquery_dataset_iam_member" "ui_reader_trace" {
  dataset_id = google_bigquery_dataset.pfas_trace["pfas_trace"].dataset_id
  role       = "roles/bigquery.dataViewer"
  member     = google_service_account.ui_reader.member
}

resource "google_bigquery_dataset_iam_member" "predictor_import" {
  dataset_id = google_bigquery_dataset.pfas_import.dataset_id
  role       = "roles/bigquery.dataViewer"
  member     = google_service_account.predictor.member
}

resource "google_bigquery_dataset_iam_member" "predictor_trace" {
  for_each   = google_bigquery_dataset.pfas_trace
  dataset_id = each.value.dataset_id
  role       = "roles/bigquery.dataEditor"
  member     = google_service_account.predictor.member
}
