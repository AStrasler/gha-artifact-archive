"""R2 client construction stays compatible with Cloudflare and hides secret values."""

from __future__ import annotations

import pytest
from botocore.exceptions import ClientError

from archiver.r2_api import BucketUnavailable, R2Store, r2_store_from_env


def test_client_uses_r2_endpoint_and_checksums_only_when_required(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}

    def fake_client(*_args: object, **kwargs: object) -> object:
        captured.update(kwargs)
        return object()

    monkeypatch.setenv("R2_ACCOUNT_ID", "account-should-not-leak")
    monkeypatch.setenv("R2_ACCESS_KEY_ID", "access-key")
    monkeypatch.setenv("R2_SECRET_ACCESS_KEY", "secret-key")
    monkeypatch.setenv("R2_BUCKET", "bucket-name")
    monkeypatch.setattr("archiver.r2_api.boto3.client", fake_client)

    r2_store_from_env()

    config = captured["config"]
    assert config.request_checksum_calculation == "when_required"
    assert config.response_checksum_validation == "when_required"
    assert captured["region_name"] == "auto"
    assert captured["endpoint_url"] == "https://account-should-not-leak.r2.cloudflarestorage.com"
    assert captured["aws_access_key_id"] == "access-key"
    assert captured["aws_secret_access_key"] == "secret-key"


def test_missing_bucket_error_does_not_include_the_bucket_or_account() -> None:
    class FakeClient:
        def head_bucket(self, **_kwargs: object) -> None:
            raise ClientError(
                {"Error": {"Code": "NoSuchBucket", "Message": "bucket-name account-should-not-leak"}},
                "HeadBucket",
            )

    store = R2Store(FakeClient(), bucket="bucket-name")
    with pytest.raises(BucketUnavailable) as raised:
        store.head_bucket()
    message = str(raised.value)
    assert "bucket-name" not in message
    assert "account-should-not-leak" not in message
    assert "missing" in message
