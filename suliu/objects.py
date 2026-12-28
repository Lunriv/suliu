"""M03 的对象存储边界。只接受平台分配的键，不转发外部地址或桶凭据。"""

from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO
from uuid import UUID

from .config import FileSettings


class ObjectUnavailable(Exception):
    pass


@dataclass(frozen=True)
class Volume:
    data: bytes
    digest: str
    members: int


class Originals:
    def __init__(self, settings: FileSettings):
        from minio import Minio
        from minio.error import MinioException
        from urllib3 import PoolManager, Timeout
        from urllib3.exceptions import HTTPError

        self.transport_errors = (MinioException, HTTPError)
        self.binding = settings.binding
        self.route = ("https://" if settings.secure else "http://") + settings.endpoint
        self.bucket = settings.bucket
        self.client = Minio(
            settings.endpoint,
            settings.access_key.get_secret_value(),
            settings.secret_key.get_secret_value(),
            secure=settings.secure,
            http_client=PoolManager(
                timeout=Timeout(
                    connect=settings.connect_timeout_seconds,
                    read=settings.read_timeout_seconds,
                ),
                retries=False,
            ),
        )

    def verify_bucket(self):
        if self.client.get_bucket_versioning(self.bucket).status != "Enabled":
            raise ObjectUnavailable("versioning_required")

    def put(self, ref: UUID, volume: Volume) -> str:
        key = f"originals/{ref}"
        size = len(volume.data)
        version = self.client.put_object(
            self.bucket,
            key,
            BytesIO(volume.data),
            size,
            content_type="application/json",
        ).version_id
        if not version or version == "null":
            raise ObjectUnavailable("versioning_required")
        self.verify(ref, version, size, volume.digest)
        return version

    def verify(self, ref: UUID, version: str, size: int, digest: str):
        stream = self.client.get_object(
            self.bucket, f"originals/{ref}", version_id=version
        )
        try:
            data = stream.read(size + 1)
            if (
                stream.headers.get("x-amz-version-id") != version
                or stream.headers.get("Content-Type") != "application/json"
                or len(data) != size
                or sha256(data).hexdigest() != digest
            ):
                raise ObjectUnavailable("unverified_original")
        finally:
            stream.close()
            stream.release_conn()

    def remove(self, ref: UUID, version: str):
        self.client.remove_object(self.bucket, f"originals/{ref}", version_id=version)
        self.verify_absent(ref, version)

    def verify_absent(self, ref: UUID, version: str):
        from minio.error import S3Error

        key = f"originals/{ref}"
        try:
            self.client.stat_object(self.bucket, key, version_id=version)
        except S3Error as exc:
            if exc.code in ("NoSuchKey", "NoSuchVersion", "NoSuchObject"):
                return
            raise
        raise ObjectUnavailable("object_still_present")

    def discard(self, ref: UUID):
        # 写入确认丢失时也仅检查本次未绑定的唯一键。
        key = f"originals/{ref}"
        for obj in self.client.list_objects(
            self.bucket, prefix=key, include_version=True
        ):
            if obj.object_name == key:
                self.remove(ref, obj.version_id)
