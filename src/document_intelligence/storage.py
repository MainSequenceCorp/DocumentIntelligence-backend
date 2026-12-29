"""Private content stores. A reference is an opaque key, never a URL."""

import os
import socket
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlparse
from uuid import UUID

import requests
from mainsequence.client.client import MainSequenceClient

from .native_pdf import MAX_BYTES
from .store import Fault, require, uid


class LocalVault:
    def __init__(self, root: Path):
        self.root = root
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        require(not root.is_symlink() and root.stat().st_mode & 0o077 == 0, 503, "unsafe_vault")

    def put(self, content):
        key = uid()
        with os.fdopen(
            os.open(self.root / key, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb"
        ) as file:
            file.write(content)
            file.flush()
            os.fsync(file.fileno())
        return key

    def get(self, key):
        return (self.root / str(UUID(key))).read_bytes()

    def delete(self, key):
        (self.root / str(UUID(key))).unlink(missing_ok=True)

    def objects(self):
        for item in self.root.iterdir():
            if item.is_file():
                yield item.name, item.stat().st_mtime


class S3Vault:
    """Dedicated, private service bucket using workload IAM and server-side encryption."""

    def __init__(self, bucket, prefix):
        import boto3

        self.client = boto3.client("s3")
        self.bucket = bucket
        self.prefix = prefix + "/"

    def put(self, content):
        key = uid()
        self.client.put_object(
            Bucket=self.bucket,
            Key=self.prefix + key,
            Body=content,
            IfNoneMatch="*",
            ServerSideEncryption="AES256",
        )
        return key

    def get(self, key):
        stream = self.client.get_object(Bucket=self.bucket, Key=self.prefix + str(UUID(key)))[
            "Body"
        ]
        try:
            return stream.read(MAX_BYTES + 1)
        finally:
            stream.close()

    def delete(self, key):
        self.client.delete_object(Bucket=self.bucket, Key=self.prefix + str(UUID(key)))

    def objects(self):
        for page in self.client.get_paginator("list_objects_v2").paginate(
            Bucket=self.bucket, Prefix=self.prefix
        ):
            for item in page.get("Contents", []):
                yield item["Key"][len(self.prefix) :], item["LastModified"].timestamp()


def validate_path(name):
    require(
        name
        and name.isprintable()
        and not any(c in name for c in "\\%?#:")
        and all(part not in ("", ".", "..") for part in name.rstrip("/").split("/")),
        403,
        "invalid_source",
    )


class Artifacts:
    """Operator-delegated folder grants intersected with runtime read access."""

    def __init__(self, environment, hosts, client=None):
        self.environment = environment
        self.hosts = hosts
        self.client = client

    def get(self, path, **params):
        client = self.client or MainSequenceClient.default()
        return client.request(
            "GET",
            path,
            params={**params, "organization_environment_uid": self.environment},
            timeout=15,
        )

    def allowed(self, principal, bucket, prefix):
        validate_path(prefix)
        require(
            any(
                prefix.startswith(p) and p.endswith("/") for p in principal.folders.get(bucket, [])
            ),
            403,
            "artifact_forbidden",
        )

    def browse(self, principal, selector):
        bucket = selector["bucket_uid"]
        pending = [selector["prefix"]]
        seen = set()
        while pending:
            prefix = pending.pop()
            self.allowed(principal, bucket, prefix)
            if prefix in seen:
                continue
            seen.add(prefix)
            require(len(seen) <= 1000, 413, "folder_limit")
            page = 1
            while True:
                data = self.get(
                    f"buckets/{UUID(bucket)}/browse/", prefix=prefix, page=page, page_size=100
                )
                require(
                    data["bucket_uid"] == bucket and data["current_prefix"] == prefix,
                    409,
                    "source_changed",
                )
                if selector["recursive"] and page == 1:
                    for folder in data["folders"]:
                        child = folder["prefix"]
                        require(
                            child.startswith(prefix) and child.endswith("/"), 403, "invalid_source"
                        )
                        pending.append(child)
                for item in data["files"]:
                    require(item["name"].startswith(prefix), 403, "invalid_source")
                    yield str(UUID(item["uid"]))
                if not data["pagination"]["has_next"]:
                    break
                page += 1
                require(page <= 1000, 413, "source_limit")

    def authorize(self, principal, key, selector=None):
        try:
            item = self.get(f"artifacts/{UUID(key)}/")
        except Exception:
            raise Fault(403, "artifact_unavailable") from None
        require(
            item["uid"] == key and item["organization_environment_uid"] == self.environment,
            403,
            "artifact_forbidden",
        )
        self.allowed(principal, item["bucket_uid"], item["name"])
        if selector:
            name = item["name"]
            prefix = selector["prefix"]
            require(
                item["bucket_uid"] == selector["bucket_uid"]
                and name.startswith(prefix)
                and (selector["recursive"] or "/" not in name[len(prefix) :]),
                409,
                "source_changed",
            )
        return item

    def read(self, principal, key, selector=None):
        item = self.authorize(principal, key, selector)
        data = download(item["content"], self.hosts, MAX_BYTES)
        latest = self.authorize(principal, key, selector)
        require(
            all(latest.get(k) == item.get(k) for k in ("creation_date", "bucket_uid", "name")),
            409,
            "source_changed",
        )
        return bytes(data)


@contextmanager
def storage_transport(operation):
    """Never include signed addresses, provider bodies or credentials in failures."""
    try:
        yield
    except requests.RequestException as exc:
        reason = "connection_failed"
        if isinstance(exc, requests.exceptions.SSLError):
            reason = "tls_failed"
        elif isinstance(exc, requests.ConnectTimeout):
            reason = "connect_timeout"
        elif isinstance(exc, requests.Timeout):
            reason = "read_timeout"
        elif isinstance(exc, requests.exceptions.ProxyError):
            reason = "proxy_failed"
        else:
            cause = exc
            for _ in range(8):
                if isinstance(cause, socket.gaierror):
                    reason = "dns_failed"
                    break
                if not cause:
                    break
                cause = cause.__cause__ or cause.__context__
        raise Fault(503, f"storage_{operation}_{reason}") from None


def download(url, hosts, limit):
    parsed = urlparse(url)
    require(
        parsed.scheme == "https"
        and parsed.hostname in hosts
        and not parsed.username
        and parsed.port in (None, 443),
        403,
        "storage_host_denied",
    )
    with (
        storage_transport("download"),
        requests.get(url, stream=True, allow_redirects=False, timeout=(20, 45)) as answer,
    ):
        require(answer.status_code == 200, 503, "artifact_unavailable")
        length = answer.headers.get("Content-Length", "")
        require(
            length.isdigit()
            and 0 < int(length) <= limit
            and answer.headers.get("Content-Encoding", "identity") == "identity",
            422,
            "invalid_snapshot",
        )
        data = bytearray()
        for chunk in answer.iter_content(65536):
            data.extend(chunk)
            require(len(data) <= limit, 413, "input_too_large")
        require(len(data) == int(length), 409, "incomplete_snapshot")
        return bytes(data)
