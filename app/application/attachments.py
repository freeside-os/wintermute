"""Screenshot attachment validation, filename sanitization, and disk storage helpers."""

from __future__ import annotations

import re
import shutil
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from app.domain.models import Attachment, new_id, utcnow_iso

ALLOWED_IMAGE_MIMES: frozenset[str] = frozenset(
    {
        "image/png",
        "image/jpeg",
        "image/webp",
        "image/gif",
    }
)

MIME_TO_EXTENSION: dict[str, str] = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
}

MAX_ATTACHMENT_BYTES: int = 10 * 1024 * 1024  # 10 MB
MAX_ATTACHMENTS_PER_MESSAGE: int = 5

_UNSAFE_FILENAME_CHARS_RE = re.compile(r"[^A-Za-z0-9._-]+")
_MULTI_UNDERSCORE_RE = re.compile(r"_+")
_SAFE_SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")


class AttachmentValidationError(ValueError):
    """Raised when an uploaded attachment fails MIME, magic-byte, size, or count validation."""


@dataclass(frozen=True, slots=True)
class ValidatedUpload:
    """Validated in-memory image upload ready to persist to disk and SQLite."""

    filename: str
    mime_type: str
    data: bytes

    @property
    def size_bytes(self) -> int:
        return len(self.data)


def detect_image_mime(data: bytes) -> str | None:
    """Inspect leading magic bytes and return the allowlisted raster image MIME type, or None."""
    if len(data) >= 8 and data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if len(data) >= 3 and data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if len(data) >= 6 and data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def sanitize_attachment_filename(raw_name: str | None, mime_type: str) -> str:
    """Strip directory components, restrict characters, and guarantee a safe fallback filename."""
    ext = MIME_TO_EXTENSION.get(mime_type, ".png")
    fallback = f"screenshot{ext}"
    if not raw_name:
        return fallback

    # Strip both POSIX and Windows directory separators
    base = raw_name.replace("\\", "/").rsplit("/", 1)[-1].strip()
    if not base:
        return fallback

    cleaned = _UNSAFE_FILENAME_CHARS_RE.sub("_", base)
    # Prevent '..' sequences anywhere in the filename
    while ".." in cleaned:
        cleaned = cleaned.replace("..", ".")
    cleaned = _MULTI_UNDERSCORE_RE.sub("_", cleaned).strip("._-")
    if not cleaned:
        return fallback

    stem, dot, suffix = cleaned.rpartition(".")
    if dot and stem and suffix:
        safe_ext = f".{suffix.lower()[:8]}"
        safe_stem = stem[:48].rstrip("._-") or "screenshot"
        result = f"{safe_stem}{safe_ext}"
    else:
        result = f"{cleaned[:48].rstrip('._-') or 'screenshot'}{ext}"

    if not _SAFE_SEGMENT_RE.match(result):
        return fallback
    return result


def validate_image_upload(
    data: bytes,
    *,
    filename: str | None = None,
    declared_mime: str | None = None,
    max_bytes: int = MAX_ATTACHMENT_BYTES,
) -> ValidatedUpload:
    """Validate an uploaded image's size, declared MIME, and magic bytes."""
    if not data:
        raise AttachmentValidationError("Uploaded attachment is empty.")
    if len(data) > max_bytes:
        limit_mb = max_bytes / (1024 * 1024)
        raise AttachmentValidationError(
            f"Attachment exceeds maximum allowed size of {limit_mb:.0f} MB."
        )

    normalized_declared = ""
    if declared_mime:
        normalized_declared = declared_mime.split(";", 1)[0].strip().lower()
        if normalized_declared and normalized_declared not in ALLOWED_IMAGE_MIMES:
            raise AttachmentValidationError(
                f"Unsupported image MIME type '{normalized_declared}'. "
                f"Allowed types: {', '.join(sorted(ALLOWED_IMAGE_MIMES))}."
            )

    detected = detect_image_mime(data)
    if detected is None or detected not in ALLOWED_IMAGE_MIMES:
        raise AttachmentValidationError(
            "File content is not a valid PNG, JPEG, WebP, or GIF image."
        )

    if normalized_declared and normalized_declared != detected:
        raise AttachmentValidationError(
            f"Declared MIME type '{normalized_declared}' does not match "
            f"detected image format '{detected}'."
        )

    safe_name = sanitize_attachment_filename(filename, detected)
    return ValidatedUpload(filename=safe_name, mime_type=detected, data=data)


def validate_image_uploads(
    raw_uploads: Sequence[tuple[str | None, str | None, bytes]],
    *,
    max_count: int = MAX_ATTACHMENTS_PER_MESSAGE,
    max_bytes: int = MAX_ATTACHMENT_BYTES,
) -> list[ValidatedUpload]:
    """Validate a batch of `(filename, declared_mime, data)` uploads."""
    if len(raw_uploads) > max_count:
        raise AttachmentValidationError(
            f"Too many attachments ({len(raw_uploads)}); maximum allowed per message is {max_count}."
        )
    return [
        validate_image_upload(
            data,
            filename=fname,
            declared_mime=mime,
            max_bytes=max_bytes,
        )
        for fname, mime, data in raw_uploads
    ]


def _validate_safe_segment(segment: str, label: str) -> str:
    cleaned = (segment or "").strip()
    if not cleaned or ".." in cleaned or "/" in cleaned or "\\" in cleaned:
        raise ValueError(f"Invalid {label}: path traversal or separator rejected.")
    if not _SAFE_SEGMENT_RE.match(cleaned):
        raise ValueError(f"Invalid {label}: disallowed characters.")
    return cleaned


def persist_uploads_to_disk(
    app_data_dir: Path,
    task_id: str,
    uploads: Sequence[ValidatedUpload],
    *,
    message_id: str | None = None,
) -> list[Attachment]:
    """Write validated image uploads under `app_data_dir / 'attachments' / task_id / ...`."""
    if not uploads:
        return []
    safe_task_id = _validate_safe_segment(task_id, "task_id")
    attachments_root = (app_data_dir / "attachments").resolve()
    task_dir = (attachments_root / safe_task_id).resolve()
    if task_dir != attachments_root and not task_dir.is_relative_to(attachments_root):
        raise PermissionError(f"Attachment directory escapes allowed root '{attachments_root}'.")
    task_dir.mkdir(parents=True, exist_ok=True)

    saved: list[Attachment] = []
    created_at = utcnow_iso()
    for upload in uploads:
        att_id = new_id("att")
        disk_name = f"{att_id}_{upload.filename}"
        _validate_safe_segment(disk_name, "attachment filename")
        target_path = (task_dir / disk_name).resolve()
        if not target_path.is_relative_to(task_dir):
            raise PermissionError(f"Attachment path escapes task directory '{task_dir}'.")
        target_path.write_bytes(upload.data)
        relpath = f"attachments/{safe_task_id}/{disk_name}"
        saved.append(
            Attachment(
                id=att_id,
                task_id=safe_task_id,
                message_id=message_id,
                filename=upload.filename,
                mime_type=upload.mime_type,
                size_bytes=upload.size_bytes,
                storage_relpath=relpath,
                created_at=created_at,
            )
        )
    return saved


def delete_task_attachments_dir(app_data_dir: Path, task_id: str) -> None:
    """Remove a session's on-disk attachment directory if it exists."""
    try:
        safe_task_id = _validate_safe_segment(task_id, "task_id")
    except ValueError:
        return
    attachments_root = (app_data_dir / "attachments").resolve()
    task_dir = (attachments_root / safe_task_id).resolve()
    if not task_dir.is_relative_to(attachments_root) or task_dir == attachments_root:
        return
    if task_dir.exists():
        shutil.rmtree(task_dir, ignore_errors=True)
