"""Unit tests for screenshot attachment validation, sanitization, and disk persistence."""

from __future__ import annotations

from pathlib import Path

import pytest

from app.application.attachments import (
    MAX_ATTACHMENT_BYTES,
    MAX_ATTACHMENTS_PER_MESSAGE,
    AttachmentValidationError,
    delete_task_attachments_dir,
    detect_image_mime,
    persist_uploads_to_disk,
    sanitize_attachment_filename,
    validate_image_upload,
    validate_image_uploads,
)

PNG_HEADER = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
JPEG_HEADER = b"\xff\xd8\xff\xe0" + b"\x00" * 32
WEBP_HEADER = b"RIFF\x24\x00\x00\x00WEBP" + b"\x00" * 32
GIF_HEADER = b"GIF89a" + b"\x00" * 32


def test_detect_image_mime_supported_and_unsupported() -> None:
    assert detect_image_mime(PNG_HEADER) == "image/png"
    assert detect_image_mime(JPEG_HEADER) == "image/jpeg"
    assert detect_image_mime(WEBP_HEADER) == "image/webp"
    assert detect_image_mime(GIF_HEADER) == "image/gif"
    assert detect_image_mime(b"<svg xmlns='http://www.w3.org/2000/svg'></svg>") is None
    assert detect_image_mime(b"<html><body>nope</body></html>") is None
    assert detect_image_mime(b"arbitrary bytes") is None


def test_sanitize_attachment_filename() -> None:
    assert sanitize_attachment_filename("../../etc/passwd.png", "image/png") == "passwd.png"
    assert sanitize_attachment_filename("C:\\Users\\dq\\shot..png", "image/png") == "shot.png"
    assert sanitize_attachment_filename("", "image/png") == "screenshot.png"
    assert sanitize_attachment_filename("...", "image/png") == "screenshot.png"
    long_name = "a" * 120 + ".png"
    sanitized = sanitize_attachment_filename(long_name, "image/png")
    assert len(sanitized) <= 80
    assert sanitized.endswith(".png")


def test_validate_image_upload_rejects_invalid_inputs() -> None:
    with pytest.raises(AttachmentValidationError, match="empty"):
        validate_image_upload(b"", filename="shot.png", declared_mime="image/png")

    with pytest.raises(AttachmentValidationError, match="exceeds"):
        validate_image_upload(
            b"\x89PNG\r\n\x1a\n" + b"0" * MAX_ATTACHMENT_BYTES,
            filename="big.png",
            declared_mime="image/png",
        )

    with pytest.raises(AttachmentValidationError, match="Unsupported image"):
        validate_image_upload(b"<svg></svg>", filename="icon.svg", declared_mime="image/svg+xml")

    with pytest.raises(AttachmentValidationError, match="does not match"):
        validate_image_upload(JPEG_HEADER, filename="fake.png", declared_mime="image/png")

    valid = validate_image_upload(WEBP_HEADER, filename="ok.webp", declared_mime="image/webp")
    assert valid.mime_type == "image/webp"
    assert valid.filename == "ok.webp"


def test_validate_image_uploads_enforces_max_count() -> None:
    too_many = [("a.png", "image/png", PNG_HEADER)] * (MAX_ATTACHMENTS_PER_MESSAGE + 1)
    with pytest.raises(AttachmentValidationError, match="Too many"):
        validate_image_uploads(too_many)


def test_persist_and_delete_task_attachments_dir_and_traversal_guards(tmp_path: Path) -> None:
    upload = validate_image_upload(PNG_HEADER, filename="shot.png", declared_mime="image/png")

    with pytest.raises(ValueError, match="Invalid task_id"):
        persist_uploads_to_disk(tmp_path, "../escape", [upload])

    with pytest.raises(ValueError, match="Invalid task_id"):
        persist_uploads_to_disk(tmp_path, ".", [upload])

    saved = persist_uploads_to_disk(tmp_path, "session_123", [upload], message_id="msg_1")
    assert len(saved) == 1
    att_file = tmp_path / saved[0].storage_relpath
    assert att_file.is_file()
    assert att_file.read_bytes() == PNG_HEADER

    delete_task_attachments_dir(tmp_path, "session_123")
    assert not (tmp_path / "attachments" / "session_123").exists()
