import uuid
from contextlib import closing
from hashlib import sha256 as digest_sha256
from urllib.parse import urlsplit

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

_EXTENSION_BY_CONTENT_TYPE = {
    "image/jpeg": "jpg",
    "image/png": "png",
    "image/webp": "webp",
}


class UnsupportedContentTypeError(Exception):
    """content_type файла не входит в allowlist фотографий товара."""


class PhotoStorage:
    """Загружает файлы фотографий товаров в S3. Ключ (`s3_key`) — случайный
    UUID + расширение по content_type, не зависит от имени исходного файла
    продавца (нет коллизий, не раскрывает исходное имя файла).
    """

    def __init__(self, *, bucket: str, region: str | None = None, endpoint_url: str | None = None, client=None):
        self.bucket = bucket
        if client is not None:
            self.client = client
        else:
            client_kwargs = {"region_name": region}
            if endpoint_url:
                client_kwargs["endpoint_url"] = endpoint_url
            self.client = boto3.client("s3", **client_kwargs)

    def upload(self, file_bytes: bytes, content_type: str) -> str:
        extension = _EXTENSION_BY_CONTENT_TYPE.get(content_type)
        if extension is None:
            raise UnsupportedContentTypeError(f"Неподдерживаемый тип файла '{content_type}'")

        s3_key = f"greenmarket/seller-products/{uuid.uuid4()}.{extension}"
        self.client.put_object(Bucket=self.bucket, Key=s3_key, Body=file_bytes, ContentType=content_type)
        return s3_key


class PrilavokPhotoStorage:
    """Private pilot bucket with stable keys and SHA-256 verification before reuse."""

    connect_timeout = 2
    read_timeout = 8
    verification_workers = 16

    def __init__(self, *, bucket: str, region: str = "us-east-1", endpoint_url: str = "", client=None):
        if not bucket or (endpoint_url and urlsplit(endpoint_url).scheme != "https"):
            raise ValueError("Prilavok requires a private S3 bucket and an HTTPS endpoint")
        self.bucket = bucket
        self.client = client if client is not None else boto3.client(
            "s3", region_name=region, endpoint_url=endpoint_url or None,
            config=Config(
                signature_version="s3v4", connect_timeout=self.connect_timeout, read_timeout=self.read_timeout,
                retries={"total_max_attempts": 1}, request_checksum_calculation="when_required",
                max_pool_connections=self.verification_workers,
            ),
        )

    @staticmethod
    def key(seller_id: int, submission_id: str, draft_item_id: str, content_type: str) -> str:
        extension = _EXTENSION_BY_CONTENT_TYPE[content_type]
        return f"prilavok/{seller_id}/{submission_id}/{draft_item_id}.{extension}"

    def matches(self, key: str, *, content_type: str, size: int, sha256: str) -> bool:
        try:
            existing = self.client.get_object(Bucket=self.bucket, Key=key)
        except ClientError as exc:
            if exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode") == 404:
                return False
            raise
        with closing(existing["Body"]) as body:
            return (
                existing.get("Metadata", {}).get("sha256") == sha256
                and existing.get("ContentLength") == size
                and existing.get("ContentType") == content_type
                and digest_sha256(body.read(size + 1)).hexdigest() == sha256
            )

    def put(self, key: str, data: bytes, *, content_type: str, sha256: str) -> None:
        self.client.put_object(
            Bucket=self.bucket, Key=key, Body=data, ContentType=content_type, Metadata={"sha256": sha256},
        )

    def signed_url(self, key: str) -> str:
        return self.client.generate_presigned_url(
            "get_object", Params={"Bucket": self.bucket, "Key": key}, ExpiresIn=900,
        )


def build_photo_url(s3_key: str, *, bucket: str, region: str, public_base_url: str = "") -> str:
    """`public_base_url`, если задан, полностью заменяет схему построения URL —
    нужен для S3-совместимых хранилищ вроде Cloudflare R2, где публичный домен
    не выводится из bucket/region (в отличие от AWS S3)."""
    if public_base_url:
        return f"{public_base_url.rstrip('/')}/{s3_key}"
    return f"https://{bucket}.s3.{region}.amazonaws.com/{s3_key}"
