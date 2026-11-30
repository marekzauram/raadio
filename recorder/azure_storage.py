"""Optional Azure Blob backend. Authentication uses a managed identity, not account keys."""

import json
import logging
import tempfile
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import PurePosixPath

from azure.core.exceptions import AzureError, HttpResponseError, ResourceExistsError, ResourceNotFoundError
from azure.identity import DefaultAzureCredential
from azure.storage.blob import (
    BlobSasPermissions, BlobServiceClient, ContentSettings, generate_blob_sas,
)


class StorageBusy(Exception):
    pass


class AzureStorage:
    kind = "azure"

    def __init__(self, env, service=None):
        self.credential = None
        if service is None:
            self.credential = DefaultAzureCredential(
                managed_identity_client_id=env.get("AZURE_CLIENT_ID") or None,
            )
            service = BlobServiceClient(env["AZURE_STORAGE_ACCOUNT_URL"], credential=self.credential)
        self.service = service
        self.container = service.get_container_client(env.get("AZURE_STORAGE_CONTAINER", "raadio"))

    def blob(self, key):
        path = PurePosixPath(key)
        if not key or path.is_absolute() or ".." in path.parts or "\\" in key:
            raise ValueError(f"Invalid blob key: {key}")
        return self.container.get_blob_client(key)

    def get_json(self, key, default=None):
        try:
            return json.loads(self.blob(key).download_blob().readall())
        except ResourceNotFoundError:
            return default

    def put_json(self, key, data):
        self.blob(key).upload_blob(
            json.dumps(data, ensure_ascii=False).encode(), overwrite=True,
            content_settings=ContentSettings(content_type="application/json"),
        )

    def create_json(self, key, data):
        try:
            self.blob(key).upload_blob(
                json.dumps(data, ensure_ascii=False).encode(), overwrite=False,
                content_settings=ContentSettings(content_type="application/json"),
            )
            return True
        except ResourceExistsError:
            return False

    def put_file(self, path, key, content_type="audio/mpeg"):
        with open(path, "rb") as source:
            self.blob(key).upload_blob(
                source, overwrite=True, content_settings=ContentSettings(content_type=content_type),
            )

    def get_file(self, key, path):
        with open(path, "wb") as target:
            self.blob(key).download_blob().readinto(target)

    def list(self, prefix):
        return [(blob.name, blob.size) for blob in self.container.list_blobs(name_starts_with=prefix)]

    def exists(self, key):
        return self.blob(key).exists()

    def copy(self, src, dst, content_type="audio/mpeg"):
        with tempfile.TemporaryFile() as temp:
            self.blob(src).download_blob().readinto(temp)
            temp.seek(0)
            self.blob(dst).upload_blob(
                temp, overwrite=True, content_settings=ContentSettings(content_type=content_type),
            )

    def delete(self, keys):
        for key in keys:
            try:
                self.blob(key).delete_blob()
            except ResourceNotFoundError:
                continue

    def audio_url(self, key, filename=None):
        blob = self.blob(key)
        now = datetime.now(timezone.utc)
        start, expiry = now - timedelta(minutes=5), now + timedelta(hours=2)
        delegation = self.service.get_user_delegation_key(start, expiry)
        options = {}
        if filename:
            from urllib.parse import quote
            options["content_disposition"] = f"attachment; filename*=UTF-8''{quote(filename, safe='')}"
        sas = generate_blob_sas(
            self.service.account_name, self.container.container_name, key,
            user_delegation_key=delegation, permission=BlobSasPermissions(read=True),
            start=start, expiry=expiry, protocol="https", **options,
        )
        return f"{blob.url}?{sas}"

    @contextmanager
    def lock(self, name):
        blob = self.blob(f"azure/locks/{name}")
        try:
            blob.upload_blob(b"", overwrite=False)
        except ResourceExistsError:
            pass
        try:
            lease = blob.acquire_lease(lease_duration=60)
        except AzureError as error:
            if error.error_code == "LeaseAlreadyPresent":
                raise StorageBusy(name) from error
            raise
        stopped = threading.Event()
        errors = []

        def renew():
            while not stopped.wait(20):
                try:
                    lease.renew()
                except HttpResponseError as error:
                    logging.exception("Azure storage lease renewal failed: %s", name)
                    errors.append(error)
                    return

        thread = threading.Thread(target=renew, daemon=True)
        thread.start()

        def check():
            if errors:
                raise errors[0]

        try:
            yield check
            check()
        finally:
            stopped.set()
            thread.join()
            lease.release()
