# The data lake for TARGET=cloud: the same two buckets as SeaweedFS locally. Bucket names are global, so they
# carry the project id; the pipeline derives the same names (Settings.buckets in src/pfas_import/config.py).
resource "google_storage_bucket" "data" {
  for_each = toset(["raw", "import"])

  name                        = "${var.project_id}-${each.key}"
  location                    = var.location
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"

  # The data is reproducible from the source, so `make tf-destroy` may delete it (after confirmation).
  force_destroy = true

  # The source only serves its current snapshot and the pipeline overwrites one key per file, so the old
  # versions are the history: of the raw data (raw) and of what was published (import). An older version is
  # deleted once 12 newer ones exist, so 12 versions of each file are kept (the live one and 11 older ones): a
  # year of monthly runs.
  versioning {
    enabled = true
  }

  lifecycle_rule {
    condition {
      num_newer_versions = 12
      with_state         = "ARCHIVED"
    }
    action {
      type = "Delete"
    }
  }

  depends_on = [google_project_service.services]
}

# The pipeline reaches the buckets through the S3 API with an HMAC key of its service account (created by
# `make setup`, not here: Terraform would keep the secret in its state).
resource "google_storage_bucket_iam_member" "pipeline" {
  for_each = google_storage_bucket.data

  bucket = each.value.name
  role   = "roles/storage.objectAdmin"
  member = google_service_account.pipeline.member
}
