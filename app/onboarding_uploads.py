"""File-specific S3 upload grants and verification for onboarding attachments."""

import base64
import csv
import hashlib
import io
import os
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import PurePath
from typing import Literal
from urllib.parse import quote
from uuid import UUID, uuid4
from xml.etree import ElementTree
from zipfile import BadZipFile, ZipFile
from zlib import error as CompressionError

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from PIL import Image, UnidentifiedImageError
from pydantic import BaseModel, ConfigDict, Field

GRANT_SECONDS = 300
MIB = 1024 * 1024
WORKBOOK_CONTENT_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"
PHOTOS = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp"}
FORMATS = {
    "inventory": {".csv": "text/csv", ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"},
    "photo": PHOTOS,
    "branding": PHOTOS,
    "brochure": {".pdf": "application/pdf"},
}
LIMITS = {"inventory": 10, "photo": 10, "branding": 5, "brochure": 15}
UPLOAD_METADATA = ("kind", "filename", "size_bytes", "sha256", "property_reference")
FORMAT_HELP = {
    "inventory": "Choose an Excel (.xlsx) or CSV (.csv) file.",
    "photo": "Choose a JPG, PNG, or WebP photo.",
    "branding": "Choose a JPG, PNG, or WebP logo.",
    "brochure": "Choose a PDF brochure.",
}
Kind = Literal["inventory", "photo", "branding", "brochure"]


class InvalidFile(ValueError):
    pass


class StorageUnavailable(Exception):
    pass


class FileMissing(Exception):
    pass


class UploadRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    kind: Kind
    filename: str = Field(min_length=1, max_length=200)
    size_bytes: int
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    property_reference: str | None = Field(default=None, max_length=80)


class DraftFile(BaseModel):
    id: UUID
    attempt_id: UUID
    kind: Kind
    filename: str
    size_bytes: int
    property_reference: str | None
    status: Literal["pending", "staged", "rejected"]
    validation_error: str | None
    updated_at: datetime


class FileList(BaseModel):
    available: bool
    files: list[DraftFile]


class UploadForm(BaseModel):
    url: str
    fields: dict[str, str]
    expires_in: int = GRANT_SECONDS


class UploadGrant(BaseModel):
    file: DraftFile
    upload: UploadForm | None


@dataclass(frozen=True)
class StorageConfig:
    bucket: str
    region: str
    profile: str


def config():
    bucket = os.getenv("ONBOARDING_UPLOAD_BUCKET", "").strip()
    region = os.getenv("S3_REGION", "").strip()
    active_bucket = os.getenv("S3_BUCKET", "").strip()
    if bucket and region and bucket != active_bucket:
        profile = os.getenv("ONBOARDING_UPLOAD_AWS_PROFILE", "").strip()
        return StorageConfig(bucket, region, profile)
    return None


def validate_request(upload):
    if any(char in upload.filename for char in "/\\") or re.search(r"[\x00-\x1f\x7f]", upload.filename):
        raise InvalidFile("Choose a file with a valid filename.")
    media_type = FORMATS[upload.kind].get(PurePath(upload.filename).suffix.lower())
    if not media_type:
        raise InvalidFile(FORMAT_HELP[upload.kind])
    if upload.size_bytes < 1:
        raise InvalidFile("This file is empty. Choose a file with content.")
    if upload.size_bytes > LIMITS[upload.kind] * MIB:
        raise InvalidFile(f"Choose a file up to {LIMITS[upload.kind]} MB.")
    reference = upload.property_reference
    if upload.kind == "photo":
        if not reference or re.search(r"[\x00-\x1f\x7f]", reference):
            raise InvalidFile("Enter the property reference for this photo.")
    elif reference is not None:
        raise InvalidFile("Select Property photo to add a property reference.")
    return media_type


def object_key(row):
    return f"staged/{row['draft_id']}/{row['id']}/{row['attempt_id']}"


class StagingStorage:
    def __init__(self, settings):
        self.bucket = settings.bucket
        try:
            aws = boto3.Session(profile_name=settings.profile) if settings.profile else boto3
            self.client = aws.client("s3", region_name=settings.region,
                                     config=Config(signature_version="s3v4", connect_timeout=5, read_timeout=20))
        except (ClientError, BotoCoreError):
            raise StorageUnavailable from None

    def grant(self, row):
        fields = {
            "Content-Type": row["content_type"],
            "success_action_status": "201",
            "x-amz-checksum-algorithm": "SHA256",
            "x-amz-checksum-sha256": base64.b64encode(bytes.fromhex(row["sha256"])).decode("ascii"),
        }
        conditions = [{name: value} for name, value in fields.items()]
        conditions.append(["content-length-range", row["size_bytes"], row["size_bytes"]])
        try:
            return self.client.generate_presigned_post(
                Bucket=self.bucket, Key=object_key(row), Fields=fields,
                Conditions=conditions, ExpiresIn=GRANT_SECONDS,
            )
        except (ClientError, BotoCoreError):
            raise StorageUnavailable from None

    def _read(self, key, size, content_type, digest, version=None):
        params = {"Bucket": self.bucket, "Key": key}
        if version is not None:
            params["VersionId"] = version
        try:
            stored = self.client.get_object(**params)
            with stored["Body"] as stream:
                received_version = stored.get("VersionId")
                if not received_version or received_version == "null" or (version and received_version != version):
                    raise StorageUnavailable
                if stored["ContentLength"] != size or stored.get("ContentType") != content_type:
                    raise InvalidFile("The upload does not match the file you selected. Choose it again to retry.")
                data = stream.read(size + 1)
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") in {"NoSuchKey", "NoSuchVersion", "404", "NotFound"}:
                raise FileMissing from None
            raise StorageUnavailable from None
        except BotoCoreError:
            raise StorageUnavailable from None

        if len(data) != size or hashlib.sha256(data).hexdigest() != digest:
            raise InvalidFile("The file did not upload completely. Choose it again to retry.")
        return data, received_version

    def verify(self, row):
        data, version = self._read(object_key(row), row["size_bytes"], row["content_type"], row["sha256"])
        validate_contents(row["content_type"], data)
        return version

    def read_submitted(self, file):
        if file["bucket"] != self.bucket:
            raise StorageUnavailable
        data, _ = self._read(file["key"], file["size_bytes"], file["content_type"], file["sha256"], file["version"])
        return data

    def download_submitted(self, file):
        if file["bucket"] != self.bucket:
            raise StorageUnavailable
        try:
            return self.client.generate_presigned_url(
                "get_object", ExpiresIn=120, Params={
                    "Bucket": self.bucket, "Key": file["key"], "VersionId": file["version"],
                    "ResponseContentDisposition": "attachment; filename*=UTF-8''" + quote(file["filename"], safe=""),
                    "ResponseCacheControl": "private, no-store",
                },
            )
        except (BotoCoreError, ClientError):
            raise StorageUnavailable from None


def validate_contents(content_type, data):
    if content_type == "text/csv":
        validate_csv(data)
    elif content_type == FORMATS["inventory"][".xlsx"]:
        validate_workbook(data)
    elif content_type == "application/pdf":
        if (not re.match(rb"%PDF-[12]\.[0-9]", data)
                or not re.search(rb"startxref\s+[0-9]+\s+%%EOF\s*$", data[-2048:])):
            raise InvalidFile("The brochure could not be read as a PDF. Export it as PDF and try again.")
    else:
        validate_image(content_type, data)


def validate_csv(data):
    try:
        encoding = "utf-16" if data.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
        text = data.decode(encoding)
        if "\x00" in text:
            raise ValueError
        rows = csv.reader(io.StringIO(text, newline=""), strict=True)
        header = next((row for row in rows if any(cell.strip() for cell in row)), [])
        if sum(bool(cell.strip()) for cell in header) < 2:
            raise ValueError
        has_data = False
        for row in rows:
            has_data |= any(cell.strip() for cell in row)
        if not has_data:
            raise ValueError
    except (UnicodeError, csv.Error, ValueError):
        raise InvalidFile("Export a comma-separated CSV with column headings and at least one data row.") from None


def validate_workbook(data):
    try:
        with ZipFile(io.BytesIO(data)) as archive:
            entries = archive.infolist()
            names = {entry.filename for entry in entries}
            if (len(entries) > 2048 or len(names) != len(entries)
                    or sum(entry.file_size for entry in entries) > 80 * MIB
                    or any(entry.flag_bits & 1 for entry in entries)
                    or "xl/vbaProject.bin" in names):
                raise ValueError
            if (not {"[Content_Types].xml", "xl/workbook.xml"} <= names
                    or not any(re.fullmatch(r"xl/worksheets/[^/]+\.xml", name) for name in names)):
                raise ValueError
            types = workbook_xml(archive, "[Content_Types].xml")
            book = workbook_xml(archive, "xl/workbook.xml")
            if (types.tag.rsplit("}", 1)[-1] != "Types"
                    or not any(item.get("PartName") == "/xl/workbook.xml"
                               and item.get("ContentType") == WORKBOOK_CONTENT_TYPE for item in types)
                    or book.tag.rsplit("}", 1)[-1] != "workbook"
                    or book.find("./{*}sheets/{*}sheet") is None):
                raise ValueError
            if archive.testzip() is not None:
                raise ValueError
    except (BadZipFile, CompressionError, ElementTree.ParseError, RuntimeError, ValueError, OSError):
        raise InvalidFile("The Excel workbook could not be read. Save it as .xlsx or export it as CSV.") from None


def workbook_xml(archive, name, max_bytes=MIB):
    with archive.open(name) as part:
        data = part.read(max_bytes + 1)
    encoding = "utf-16" if data.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
    text = data.decode(encoding)
    if len(data) > max_bytes or "<!DOCTYPE" in text or "\x00" in text:
        raise ValueError
    return ElementTree.fromstring(text)


def validate_image(content_type, data):
    formats = {"image/jpeg": "JPEG", "image/png": "PNG", "image/webp": "WEBP"}
    try:
        with Image.open(io.BytesIO(data)) as image:
            if image.format != formats[content_type] or image.width * image.height > 32_000_000:
                raise ValueError
            if getattr(image, "is_animated", False):
                raise ValueError
            image.verify()
        with Image.open(io.BytesIO(data)) as image:
            image.load()
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError, SyntaxError, ValueError):
        raise InvalidFile("The image could not be read. Choose a JPG, PNG, or WebP image up to 32 megapixels.") from None


def list_files(conn, draft_id):
    return conn.execute(
        "SELECT * FROM onboarding_upload WHERE draft_id = %s ORDER BY created_at DESC, id",
        (draft_id,),
    ).fetchall()


def read_file(conn, draft_id, upload_id):
    return conn.execute(
        "SELECT * FROM onboarding_upload WHERE draft_id = %s AND id = %s",
        (draft_id, upload_id),
    ).fetchone()


def prepare_file(conn, draft_id, upload_id, upload, media_type, bucket):
    # Concurrent retries for the same file serialize on this row and get new object keys.
    row = conn.execute(
        """
        INSERT INTO onboarding_upload (draft_id, id, attempt_id, kind, filename, size_bytes,
                                       content_type, sha256, property_reference, bucket)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (draft_id, id) DO UPDATE
        SET attempt_id = EXCLUDED.attempt_id, bucket = EXCLUDED.bucket,
            status = 'pending', validation_error = NULL, updated_at = statement_timestamp()
        WHERE onboarding_upload.status <> 'staged'
          AND (onboarding_upload.kind, onboarding_upload.filename, onboarding_upload.size_bytes,
               onboarding_upload.sha256, onboarding_upload.property_reference)
            IS NOT DISTINCT FROM (EXCLUDED.kind, EXCLUDED.filename, EXCLUDED.size_bytes,
                                  EXCLUDED.sha256, EXCLUDED.property_reference)
        RETURNING *
        """,
        (draft_id, upload_id, uuid4(), upload.kind, upload.filename, upload.size_bytes,
         media_type, upload.sha256, upload.property_reference, bucket),
    ).fetchone()
    if row is not None:
        return row
    row = read_file(conn, draft_id, upload_id)
    if row and all(row[key] == getattr(upload, key) for key in UPLOAD_METADATA):
        return row
    return None


def finish_file(conn, row, *, version=None, error=None):
    return conn.execute(
        """
        UPDATE onboarding_upload
        SET status = %s, s3_version = %s, validation_error = %s, updated_at = statement_timestamp()
        WHERE draft_id = %s AND id = %s AND attempt_id = %s AND status = 'pending'
        RETURNING *
        """,
        ("staged" if version else "rejected", version, error, row["draft_id"], row["id"], row["attempt_id"]),
    ).fetchone()
