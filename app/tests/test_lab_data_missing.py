"""A market dataset missing from the environment's bucket is a clear 503, not a 500 (production, 15 Dec 2026)."""
import io
import urllib.error

import pytest

from app.lab import data as labdata


def _not_found(*_a, **_k):
    raise urllib.error.HTTPError("https://storage.googleapis.com/x", 404, "Not Found", {}, io.BytesIO(b""))


def _server_error(*_a, **_k):
    raise urllib.error.HTTPError("https://storage.googleapis.com/x", 500, "boom", {}, io.BytesIO(b""))


@pytest.fixture
def empty_bucket(monkeypatch, tmp_path):
    monkeypatch.delenv("CRI_LAB_DATASET_DIR", raising=False)
    monkeypatch.setenv("CRI_RESEARCH_DATA_BUCKET", "tiva-test-research-data")
    monkeypatch.setattr(labdata.tempfile, "gettempdir", lambda: str(tmp_path))
    monkeypatch.setattr(labdata, "_CACHE", {})
    import app.intelligence.benchmark as bm
    return monkeypatch, bm


def test_missing_dataset_is_unavailable(empty_bucket):
    mp, bm = empty_bucket
    mp.setattr(bm, "_gcs_download", _not_found)
    with pytest.raises(labdata.LabDataUnavailable, match="NGX market data .* is not loaded in this environment"):
        labdata._dataset_dir("NGX")


def test_other_storage_errors_still_raise(empty_bucket):
    mp, bm = empty_bucket
    mp.setattr(bm, "_gcs_download", _server_error)
    with pytest.raises(urllib.error.HTTPError):
        labdata._dataset_dir("NGX")


def test_missing_shard_is_unavailable(empty_bucket, tmp_path):
    mp, bm = empty_bucket
    mp.setattr(bm, "_gcs_get", _not_found)
    fetch = labdata._shard_fetcher("US")
    with pytest.raises(labdata.LabDataUnavailable):
        fetch("AAPL.csv.gz", tmp_path / "AAPL.csv.gz")
