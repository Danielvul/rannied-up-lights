"""Hippius S3 access: JSON state files, clip objects, presigned upload links.

Settings come from the environment (on the VM: /etc/opencorn/secrets.env via systemd):
  S3_ACCESS_KEY, S3_SECRET_KEY   Hippius S3 keys
  S3_ENDPOINT                    default https://s3.hippius.com
  S3_REGION                      default decentralized
  S3_BUCKET                      default opencorn
"""
import json
import os
import threading
import time

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError


class Conflict(Exception):
    """Someone else wrote the object between our read and our write."""


def make_client():
    cfg = Config(
        signature_version="s3v4",
        s3={"addressing_style": "path"},
        # botocore adds CRC32 checksums by default, which some S3-compatible stores reject
        request_checksum_calculation="when_required",
        response_checksum_validation="when_required",
        retries={"max_attempts": 3, "mode": "standard"},
        connect_timeout=5,
        read_timeout=20,
    )
    return boto3.client(
        "s3",
        endpoint_url=os.environ.get("S3_ENDPOINT", "https://s3.hippius.com"),
        region_name=os.environ.get("S3_REGION", "decentralized"),
        aws_access_key_id=os.environ.get("S3_ACCESS_KEY"),
        aws_secret_access_key=os.environ.get("S3_SECRET_KEY"),
        config=cfg,
    )


def _missing(e):
    code = e.response.get("Error", {}).get("Code", "")
    return code in ("NoSuchKey", "404", "NotFound") or e.response.get("ResponseMetadata", {}).get("HTTPStatusCode") == 404


class Store:
    def __init__(self, client=None, bucket=None):
        self.s3 = client or make_client()
        self.bucket = bucket or os.environ.get("S3_BUCKET", "opencorn")
        self._if_match = True  # turned off if the store doesn't support conditional writes
        self._lock = threading.Lock()

    # plain objects

    def get(self, key):
        """Bytes, or None if missing."""
        try:
            return self.s3.get_object(Bucket=self.bucket, Key=key)["Body"].read()
        except ClientError as e:
            if _missing(e):
                return None
            raise

    def head(self, key):
        """{size, etag}, or None if missing."""
        try:
            r = self.s3.head_object(Bucket=self.bucket, Key=key)
            return {"size": r["ContentLength"], "etag": r.get("ETag")}
        except ClientError as e:
            if _missing(e):
                return None
            raise

    def put(self, key, body, content_type="application/octet-stream"):
        self.s3.put_object(Bucket=self.bucket, Key=key, Body=body, ContentType=content_type)

    def delete(self, key):
        self.s3.delete_object(Bucket=self.bucket, Key=key)

    def list_prefixes(self, prefix):
        """The 'folders' right under prefix (which ends in /)."""
        out, token = [], None
        while True:
            kw = {"Bucket": self.bucket, "Prefix": prefix, "Delimiter": "/"}
            if token:
                kw["ContinuationToken"] = token
            r = self.s3.list_objects_v2(**kw)
            out += [p["Prefix"][len(prefix):].rstrip("/") for p in r.get("CommonPrefixes", [])]
            if not r.get("IsTruncated"):
                return out
            token = r["NextContinuationToken"]

    def list_keys(self, prefix):
        out, token = [], None
        while True:
            kw = {"Bucket": self.bucket, "Prefix": prefix}
            if token:
                kw["ContinuationToken"] = token
            r = self.s3.list_objects_v2(**kw)
            out += [o["Key"] for o in r.get("Contents", [])]
            if not r.get("IsTruncated"):
                return out
            token = r["NextContinuationToken"]

    # JSON

    def get_json(self, key, default=None):
        obj, _ = self.get_json_etag(key)
        return default if obj is None else obj

    def get_json_etag(self, key):
        try:
            r = self.s3.get_object(Bucket=self.bucket, Key=key)
            return json.loads(r["Body"].read()), r.get("ETag")
        except ClientError as e:
            if _missing(e):
                return None, None
            raise

    def put_json(self, key, obj, etag=None, create_only=False):
        """Write JSON. With etag: only if unchanged since read. create_only: only if missing.
        Raises Conflict when the condition fails."""
        body = json.dumps(obj, indent=1).encode()
        kw = {"Bucket": self.bucket, "Key": key, "Body": body, "ContentType": "application/json"}
        if self._if_match:
            if etag:
                kw["IfMatch"] = etag
            elif create_only:
                kw["IfNoneMatch"] = "*"
        try:
            self.s3.put_object(**kw)
        except ClientError as e:
            code = e.response.get("Error", {}).get("Code", "")
            status = e.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
            if code in ("PreconditionFailed", "ConditionalRequestConflict") or status in (409, 412):
                raise Conflict(key) from e
            if code in ("NotImplemented", "InvalidArgument") and ("IfMatch" in kw or "IfNoneMatch" in kw):
                self._if_match = False  # store can't do conditional writes: plain writes from now on
                kw.pop("IfMatch", None)
                kw.pop("IfNoneMatch", None)
                self.s3.put_object(**kw)
                return
            raise

    def update_json(self, key, fn, default=None, tries=5):
        """Read-modify-write with a conditional put, retried on conflict. fn(obj) returns the new obj.
        The pipeline can use this too, so neither side loses the other's fields."""
        with self._lock:
            for i in range(tries):
                obj, etag = self.get_json_etag(key)
                new = fn(json.loads(json.dumps(default)) if obj is None else obj)
                try:
                    self.put_json(key, new, etag=etag, create_only=etag is None)
                    return new
                except Conflict:
                    time.sleep(0.05 * (i + 1))
            raise Conflict(key)

    # upload links

    def presign_put(self, key, expires_s, content_length=None):
        params = {"Bucket": self.bucket, "Key": key}
        if content_length is not None:
            params["ContentLength"] = content_length  # signed: the upload must be exactly this size
        return self.s3.generate_presigned_url("put_object", Params=params, ExpiresIn=expires_s)
