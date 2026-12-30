"""Only the API owns private Artifacts. Jobs call it using platform identity."""

import os
from datetime import datetime
from hashlib import sha256
from urllib.parse import urlparse
from uuid import UUID

import requests
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from mainsequence.client import ResourceRelease
from mainsequence.client.client import MainSequenceClient
from mainsequence.client.exceptions import NotFoundError

from .native_pdf import MAX_BYTES
from .storage import download, storage_transport
from .store import Fault, require, uid

INTERNAL = "/api/document-intelligence/internal/v1/vault/"


class ArtifactVault:
    def __init__(self, options, key):
        self.client = MainSequenceClient.default()
        self.env = str(UUID(options["DI_ENVIRONMENT_UID"]))
        self.bucket = str(UUID(options["DI_VAULT_BUCKET_UID"]))
        self.name = options["DI_PRIVATE_BUCKET"]
        self.hosts = set(filter(None, options["DI_ARTIFACT_HOSTS"].split(",")))
        self.prefix = f"di/{UUID(options['DI_ORGANIZATION_UID'])}/{self.env}/"
        self.worker = str(UUID(options["DI_EXTRACT_USER_UID"]))
        self.cleaner = str(UUID(options["DI_CLEANUP_USER_UID"]))
        require(self.worker != self.cleaner and self.hosts and len(key) == 32, 503, "invalid_vault")
        self.cipher = AESGCM(key)

    def permit(self, subject, action):
        require(
            (subject == self.worker and action in ("put", "get", "delete"))
            or (subject == self.cleaner and action in ("list", "delete")),
            403,
            "access_denied",
        )

    def get_info(self, path, **params):
        return self.client.request(
            "GET", path, params=dict(organization_environment_uid=self.env, **params), timeout=15
        )

    def check(self, item, ref):
        require(
            item["uid"] == ref
            and item["organization_environment_uid"] == self.env
            and item["bucket_uid"] == self.bucket
            and item["name"].startswith(self.prefix)
            and item["name"] == self.prefix + str(UUID(item["name"][len(self.prefix) :])),
            403,
            "vault_mismatch",
        )

    def aad(self, name):
        return (self.bucket + "/" + name).encode()

    def put(self, content):
        return self._write(content)["uid"]

    def put_verified(self, content, *, result_key=None):
        item = self._write(content, result_key=result_key)
        # Registration normally returns the signed read address. Verify the
        # actual encrypted object, with a metadata lookup for older responses.
        raw = self._download(item) if item.get("content") else self.get(item["uid"])
        return item["uid"], sha256(raw).hexdigest()

    def _write(self, content, *, result_key=None):
        require(0 < len(content) <= MAX_BYTES, 413, "invalid_vault_size")
        # A renamed or replaced Bucket must not silently become the destination.
        target = self.get_info(f"buckets/{self.bucket}/")
        require(
            target["name"] == self.name and target["organization_environment_uid"] == self.env,
            503,
            "vault_mismatch",
        )
        name = self.prefix + (str(UUID(result_key)) if result_key else uid())
        params = dict(name=name, bucket_name=self.name, organization_environment_uid=self.env)
        nonce = os.urandom(12)
        sealed = nonce + self.cipher.encrypt(nonce, content, self.aad(name))
        address = self.client.request("POST", "artifacts/upload-address/", json=params, timeout=20)
        url = address["url"]
        parsed = urlparse(url)
        require(
            parsed.scheme == "https"
            and parsed.hostname in self.hosts
            and not parsed.username
            and parsed.port in (None, 443)
            and address["method"].upper() == "PUT",
            403,
            "storage_host_denied",
        )
        with (
            storage_transport("upload"),
            requests.put(
                url,
                headers=address["headers"],
                data=sealed,
                timeout=(20, 45),
                allow_redirects=False,
            ) as response,
        ):
            require(200 <= response.status_code < 300, 503, "vault_write_failed")
        item = self.client.request(
            "POST", "artifacts/", json=dict(**params, upload_uid=address["upload_uid"]), timeout=45
        )
        ref = str(UUID(item["uid"]))
        self.check(item, ref)
        require(item["name"] == name, 503, "vault_mismatch")
        return item

    def get(self, key):
        item = self.get_info(f"artifacts/{UUID(key)}/")
        self.check(item, key)
        return self._download(item)

    def _download(self, item):
        data = download(item["content"], self.hosts, MAX_BYTES + 28)
        return self.cipher.decrypt(data[:12], data[12:], self.aad(item["name"]))

    def delete(self, key):
        path = f"artifacts/{UUID(key)}/"
        try:
            self.check(self.get_info(path), key)
            self.client.request(
                "DELETE", path, params={"organization_environment_uid": self.env}, timeout=30
            )
        except NotFoundError:
            pass

    def find_result(self, key):
        """Recover one exact private object after an interrupted publication."""
        name = self.prefix + str(UUID(key))
        match = None
        number = 1
        while True:
            page = self._browse(number)
            for record in page["files"]:
                if record["name"] == name:
                    require(match is None, 409, "ambiguous_result")
                    match = str(UUID(record["uid"]))
            if not page["pagination"]["has_next"]:
                break
            number += 1
        if not match:
            return None
        item = self.get_info(f"artifacts/{match}/")
        self.check(item, match)
        require(item["name"] == name, 403, "vault_mismatch")
        try:
            return match, self._download(item)
        except (InvalidTag, ValueError):
            raise Fault(409, "result_mismatch") from None

    def _browse(self, number):
        page = self.get_info(
            f"buckets/{self.bucket}/browse/", prefix=self.prefix, page=number, page_size=100
        )
        require(
            page["bucket_uid"] == self.bucket and page["current_prefix"] == self.prefix,
            503,
            "vault_mismatch",
        )
        return page

    def page(self, number):
        page = self._browse(number)
        items = []
        object_keys = {}
        for record in page["files"]:
            ref = str(UUID(record["uid"]))
            name = record["name"]
            require(name.startswith(self.prefix), 503, "vault_mismatch")
            key = str(UUID(name[len(self.prefix) :]))
            require(name == self.prefix + key, 503, "vault_mismatch")
            items.append((ref, datetime.fromisoformat(record["creation_date"]).timestamp()))
            object_keys[ref] = key
        # Keep the existing pairs for older cleaners. A hosted Artifact UID
        # differs from the opaque object key reserved before publication.
        return dict(items=items, object_keys=object_keys, more=page["pagination"]["has_next"])


class WorkerVault:
    def __init__(self, release_uid):
        self.api = ResourceRelease.by_uid(str(UUID(release_uid)))

    def request(self, method, path, **kwargs):
        response = self.api.request(
            method,
            INTERNAL + path,
            timeout=(10, 90),
            # Scale-to-zero API startup can exceed the transfer timeout.
            ready_timeout=300,
            idempotent=method == "GET",
            allow_redirects=False,
            **kwargs,
        )
        if response.status_code != 200:
            try:
                code = response.json()["code"]
            except (KeyError, ValueError, TypeError):
                code = None
            if response.status_code == 409 and code in ("result_mismatch", "ambiguous_result"):
                raise Fault(409, code)
            # Only known service errors can be copied into Job logs.
            allowed = {
                f"storage_{op}_{reason}"
                for op in ("upload", "download")
                for reason in (
                    "tls_failed",
                    "connect_timeout",
                    "read_timeout",
                    "proxy_failed",
                    "dns_failed",
                    "connection_failed",
                )
            }
            raise Fault(
                503,
                code
                if isinstance(code, str) and code in allowed
                else "private_storage_unavailable",
            )
        return response

    def get(self, key):
        return self.request("GET", f"{UUID(key)}/").content

    def _upload(self, content, **kwargs):
        return self.request(
            "POST", "", data=content, headers={"Content-Type": "application/octet-stream"}, **kwargs
        ).json()

    def put(self, content):
        return str(UUID(self._upload(content)["ref"]))

    def put_verified(self, content, *, result_key=None):
        params = {"verify": "true"}
        if result_key:
            params["result_key"] = str(UUID(result_key))
        result = self._upload(content, params=params)
        if result_key:
            require(result.get("result_key") == result_key, 503, "vault_protocol_mismatch")
        ref = str(UUID(result["ref"]))
        if "sha256" in result:
            return ref, result["sha256"]
        # A previous API version may ignore the query flag.
        return ref, sha256(self.get(ref)).hexdigest()

    def find_result(self, key):
        response = self.request("GET", f"results/{UUID(key)}/")
        ref = response.headers.get("X-DI-Result-Ref")
        if not ref and not response.content:
            return None
        require(ref and response.content, 409, "result_mismatch")
        return str(UUID(ref)), response.content

    def delete(self, key):
        self.request("DELETE", f"{UUID(key)}/")

    def objects(self):
        number = 1
        while True:
            page = self.request("GET", "", params={"page": number}).json()
            for ref, created in page["items"]:
                yield ref, created, page.get("object_keys", {}).get(ref)
            if not page["more"]:
                return
            number += 1
