"""Decides whether a dataset differs from the last ingested one (used by `pipeline/extract.py`).

Both hashes are of the raw file: `extract` hashes the download, `pipeline/load.py` saves the hash of the raw
file it published.
"""
from dataclasses import dataclass


@dataclass(frozen=True)
class ChangeDecision:
    changed: bool
    sha256: str
    previous_sha256: str | None


class ChangePolicy:
    def decide(self, sha256: str, previous_sha256: str | None) -> ChangeDecision:
        return ChangeDecision(
            changed=sha256 != previous_sha256,
            sha256=sha256,
            previous_sha256=previous_sha256,
        )
