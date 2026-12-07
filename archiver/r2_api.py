"""Cloudflare R2 via the S3 API. Checksums stay off unless the operation requires them."""

from __future__ import annotations

import json
import os

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

from archiver.errors import BucketUnavailable, R2Error, R2NotFound
from archiver.model import ObjectInfo


class R2Store:
    def __init__(self, client: object, bucket: str) -> None:
        self._client = client
        self._bucket = bucket

    def head_bucket(self) -> None:
        try:
            self._client.head_bucket(Bucket=self._bucket)  # type: ignore[attr-defined]
        except ClientError as error:
            if _bucket_rejected(error):
                raise BucketUnavailable(
                    "R2 bucket is missing or the R2 credentials were rejected"
                ) from None
            raise R2Error("R2 head-bucket failed") from None

    def get_json(self, key: str) -> dict | None:
        try:
            raw = self.get_bytes(key)
        except R2NotFound:
            return None
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as error:
            raise R2Error(f"R2 object {key} is not valid JSON") from error
        if not isinstance(parsed, dict):
            raise R2Error(f"R2 object {key} is not a JSON object")
        return parsed

    def put_json(self, key: str, payload: dict) -> None:
        body = (json.dumps(payload, indent=2) + "\n").encode("utf-8")
        self.put_bytes(key, body)

    def put_bytes(self, key: str, data: bytes, metadata: dict[str, str] | None = None) -> None:
        extra: dict[str, object] = {}
        if metadata:
            extra["Metadata"] = {str(name): str(value) for name, value in metadata.items()}
        try:
            self._client.put_object(Bucket=self._bucket, Key=key, Body=data, **extra)  # type: ignore[attr-defined]
        except ClientError:
            raise R2Error(f"R2 put failed for {key}") from None

    def get_bytes(self, key: str) -> bytes:
        try:
            response = self._client.get_object(Bucket=self._bucket, Key=key)  # type: ignore[attr-defined]
        except ClientError as error:
            if _missing_object(error):
                raise R2NotFound(key) from None
            raise R2Error(f"R2 get failed for {key}") from None
        body = response["Body"]
        try:
            return body.read()
        finally:
            close = getattr(body, "close", None)
            if close is not None:
                close()

    def head_metadata(self, key: str) -> dict[str, str]:
        try:
            response = self._client.head_object(Bucket=self._bucket, Key=key)  # type: ignore[attr-defined]
        except ClientError as error:
            if _missing_object(error):
                raise R2NotFound(key) from None
            raise R2Error(f"R2 head failed for {key}") from None
        raw = response.get("Metadata") or {}
        return {str(name).lower(): str(value) for name, value in raw.items()}

    def head_size(self, key: str) -> int:
        try:
            response = self._client.head_object(Bucket=self._bucket, Key=key)  # type: ignore[attr-defined]
        except ClientError as error:
            if _missing_object(error):
                raise R2NotFound(key) from None
            raise R2Error(f"R2 head failed for {key}") from None
        return int(response["ContentLength"])

    def delete(self, key: str) -> None:
        try:
            self._client.delete_object(Bucket=self._bucket, Key=key)  # type: ignore[attr-defined]
        except ClientError as error:
            if _missing_object(error):
                return
            raise R2Error(f"R2 delete failed for {key}") from None

    def list_objects(self) -> list[ObjectInfo]:
        try:
            paginator = self._client.get_paginator("list_objects_v2")  # type: ignore[attr-defined]
            found: list[ObjectInfo] = []
            for page in paginator.paginate(Bucket=self._bucket):
                for item in page.get("Contents") or []:
                    found.append(ObjectInfo(key=str(item["Key"]), size=int(item["Size"])))
            return found
        except ClientError:
            raise R2Error("R2 list failed") from None


def r2_store_from_env() -> R2Store:
    account = os.environ["R2_ACCOUNT_ID"].strip()
    bucket = os.environ["R2_BUCKET"].strip()
    client = boto3.client(
        "s3",
        endpoint_url=f"https://{account}.r2.cloudflarestorage.com",
        aws_access_key_id=os.environ["R2_ACCESS_KEY_ID"].strip(),
        aws_secret_access_key=os.environ["R2_SECRET_ACCESS_KEY"].strip(),
        region_name="auto",
        config=Config(
            signature_version="s3v4",
            s3={"addressing_style": "path"},
            request_checksum_calculation="when_required",
            response_checksum_validation="when_required",
            retries={"max_attempts": 5, "mode": "standard"},
        ),
    )
    return R2Store(client, bucket)


def _bucket_rejected(error: ClientError) -> bool:
    code = str(error.response.get("Error", {}).get("Code", ""))
    status = error.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
    return code in {
        "404",
        "NoSuchBucket",
        "403",
        "AccessDenied",
        "InvalidAccessKeyId",
        "Unauthorized",
    } or status in {401, 403, 404}


def _missing_object(error: ClientError) -> bool:
    code = str(error.response.get("Error", {}).get("Code", ""))
    status = error.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
    return code in {"404", "NoSuchKey", "NotFound"} or status == 404
