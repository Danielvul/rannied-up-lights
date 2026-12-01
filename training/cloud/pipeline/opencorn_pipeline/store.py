"""Hippius S3 (bucket opencorn), through boto3. Small helpers so the rest reads plainly."""

import json
import time
from pathlib import Path

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError


class Store:
    def __init__(self, client, bucket):
        self.s3 = client
        self.bucket = bucket

    @classmethod
    def from_settings(cls, s):
        client = boto3.client(
            "s3", endpoint_url=s.s3_endpoint, region_name=s.s3_region,
            aws_access_key_id=s.s3_access_key, aws_secret_access_key=s.s3_secret_key,
            # path-style addressing, and give up on a stalled request rather than hang the worker
            config=Config(s3={"addressing_style": "path"}, connect_timeout=15, read_timeout=60,
                          retries={"max_attempts": 5, "mode": "standard"}),
        )
        return cls(client, s.s3_bucket)

    # ------------------------------------------------------------ reading

    def keys(self, prefix):
        """(key, size) of every object under prefix."""
        pages = self.s3.get_paginator("list_objects_v2").paginate(Bucket=self.bucket, Prefix=prefix)
        for page in pages:
            for obj in page.get("Contents", []):
                yield obj["Key"], obj["Size"]

    def exists(self, key):
        try:
            self.s3.head_object(Bucket=self.bucket, Key=key)
            return True
        except ClientError as e:
            if e.response["Error"]["Code"] in ("404", "NoSuchKey", "NotFound"):
                return False
            raise

    def get_bytes(self, key):
        try:
            return self.s3.get_object(Bucket=self.bucket, Key=key)["Body"].read()
        except ClientError as e:
            if e.response["Error"]["Code"] in ("404", "NoSuchKey", "NotFound"):
                return None
            raise

    def get_json(self, key, default=None):
        raw = self.get_bytes(key)
        if raw is None:
            return default
        try:
            return json.loads(raw)
        except ValueError:
            return default

    def get_file(self, key, path):
        """Download key to path. False if it isn't there."""
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self.s3.download_file(self.bucket, key, str(path))
            return True
        except ClientError as e:
            if e.response["Error"]["Code"] in ("404", "NoSuchKey", "NotFound"):
                return False
            raise

    # ------------------------------------------------------------ writing

    def put_bytes(self, key, data, content_type="application/octet-stream"):
        self.s3.put_object(Bucket=self.bucket, Key=key, Body=data, ContentType=content_type)

    def put_json(self, key, obj):
        self.put_bytes(key, json.dumps(obj, indent=1).encode(), "application/json")

    def put_file(self, key, path):
        self.s3.upload_file(str(path), self.bucket, key)

    def update_json(self, key, changes, tries=5):
        """Read, change some fields, write only if nobody wrote in between (If-Match on the ETag, as the device
        API does), else read again and retry. A store without conditional writes gets a plain write."""
        for i in range(tries):
            try:
                r = self.s3.get_object(Bucket=self.bucket, Key=key)
                obj, etag = json.loads(r["Body"].read() or b"{}") or {}, r.get("ETag")
            except ClientError as e:
                if e.response["Error"]["Code"] not in ("404", "NoSuchKey", "NotFound"):
                    raise
                obj, etag = {}, None
            obj.update(changes)
            kw = {"Bucket": self.bucket, "Key": key, "Body": json.dumps(obj, indent=1).encode(),
                  "ContentType": "application/json"}
            if getattr(self, "_if_match", True):
                kw["IfMatch" if etag else "IfNoneMatch"] = etag or "*"
            try:
                self.s3.put_object(**kw)
                return obj
            except ClientError as e:
                code = e.response.get("Error", {}).get("Code", "")
                status = e.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
                if code in ("PreconditionFailed", "ConditionalRequestConflict") or status in (409, 412):
                    time.sleep(0.1 * (i + 1))
                    continue
                if code in ("NotImplemented", "InvalidArgument"):
                    self._if_match = False  # no conditional writes here: plain read-modify-write from now on
                    kw.pop("IfMatch", None)
                    kw.pop("IfNoneMatch", None)
                    self.s3.put_object(**kw)
                    return obj
                raise
        raise RuntimeError(f"{key}: changed by someone else {tries} times in a row")
