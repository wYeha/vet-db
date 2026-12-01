"""Генерация presigned S3 URL для оригиналов PDF.

Ключ (`pdf_s3key`) передаётся в S3 в исходном виде — boto3 корректно подписывает
не-ASCII символы и пробелы. Клиент S3 создаётся лениво, чтобы приложение
поднималось даже без заданных ключей (эндпоинт /pdf тогда вернёт 503).
"""
from functools import lru_cache
import re
from time import monotonic

import boto3
from botocore.config import Config

from . import config


class S3NotConfigured(RuntimeError):
    """S3-ключи не заданы в окружении."""


class ImageNotFound(LookupError):
    """Нет единственного подтверждённого ключа изображения."""


_IMAGE_TYPES = {
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
    ".gif": "image/gif", ".webp": "image/webp",
}


def _safe_segment(value: str) -> bool:
    return bool(value) and value not in (".", "..") and not any(
        ord(c) < 32 or ord(c) == 127 or c in "/\\:%?#" for c in value
    )


def image_content_type(filename: str) -> str:
    """Только basename растрового изображения; URL и кодированные пути запрещены."""
    if not _safe_segment(filename) or filename.startswith("."):
        raise ValueError("invalid image filename")
    mime = _IMAGE_TYPES.get("." + filename.rsplit(".", 1)[-1].lower())
    if mime is None:
        raise ValueError("unsupported image type")
    return mime


@lru_cache(maxsize=128)
def _image_keys(book_prefix: str, cache_window: int) -> tuple[str, ...]:
    # Короткий bounded cache; ошибки list не кэшируются. Подписанные URL не храним.
    pages = _client().get_paginator("list_objects_v2").paginate(
        Bucket=config.S3_BUCKET, Prefix=book_prefix,
    )
    return tuple(
        obj["Key"] for page in pages for obj in page.get("Contents", [])
        if obj["Key"].startswith(book_prefix)
    )


def presign_image(slug: str, filename: str) -> str:
    """Подписывает только уникальный ключ из listing конкретного источника."""
    mime = image_content_type(filename)
    if not _safe_segment(slug):
        raise ImageNotFound("invalid source prefix")
    prefix = f"VetAI/knowledge/data/{slug}/"
    matches = set()
    for key in _image_keys(prefix, int(monotonic() // 300)):
        relative = key[len(prefix):].split("/")
        if len(relative) != 2:
            continue
        folder, name = relative
        try:
            image_content_type(name)
        except ValueError:
            continue
        if folder == "images" and name == filename:
            matches.add(key)
        elif folder == "parsed_images" and re.fullmatch(r"img-\d+\.[a-zA-Z]+", filename):
            # '-img-29.jpeg' не совпадает с '-img-129.jpeg'.
            if name.endswith("-" + filename):
                matches.add(key)
    if len(matches) != 1:
        raise ImageNotFound("image missing or ambiguous")
    return _client().generate_presigned_url(
        "get_object",
        Params={
            "Bucket": config.S3_BUCKET, "Key": matches.pop(),
            "ResponseContentType": mime, "ResponseContentDisposition": "inline",
        },
        ExpiresIn=config.PDF_URL_TTL,
    )


@lru_cache(maxsize=1)
def _client():
    if not (config.S3_ACCESS_KEY and config.S3_SECRET_KEY):
        raise S3NotConfigured("S3 credentials (AK/SK) are not set in environment")
    return boto3.client(
        "s3",
        endpoint_url=config.S3_ENDPOINT,
        aws_access_key_id=config.S3_ACCESS_KEY,
        aws_secret_access_key=config.S3_SECRET_KEY,
        region_name=config.S3_REGION,
        config=Config(signature_version="s3v4"),
    )


def presign_pdf(s3key: str, ttl: int | None = None) -> str:
    """Возвращает presigned URL на объект в бакете. Бросает S3NotConfigured, если нет ключей."""
    ttl = ttl or config.PDF_URL_TTL
    return _client().generate_presigned_url(
        "get_object",
        Params={"Bucket": config.S3_BUCKET, "Key": s3key},
        ExpiresIn=ttl,
    )
