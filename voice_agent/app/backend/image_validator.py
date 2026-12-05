"""Decompression-bomb-safe multimodal image validation, EXIF stripping, and resizing."""

from __future__ import annotations

import base64
import hashlib
import io
import warnings
from dataclasses import dataclass

from PIL import Image, ImageOps

MAX_RAW_IMAGE_BYTES = 4 * 1024 * 1024  # 4 MB
MAX_BASE64_IMAGE_CHARS = ((MAX_RAW_IMAGE_BYTES + 2) // 3) * 4 + 64
MAX_IMAGE_PIXELS = 16_000_000
MAX_IMAGE_DIMENSION = 1536
MIN_IMAGE_DIMENSION = 280  # Required minimum per side by Microsoft-Decision-1.1 vision encoder

ALLOWED_FORMATS = {
    "PNG": ("png", "image/png"),
    "JPEG": ("jpg", "image/jpeg"),
    "WEBP": ("webp", "image/webp"),
}


class ImageValidationError(Exception):
    """Raised when an uploaded image fails security, codec, size, or dimension checks."""

    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


@dataclass(frozen=True)
class ValidatedImage:
    data: bytes
    format: str  # "png", "jpeg", "webp"
    extension: str  # "png", "jpg", "webp"
    mime_type: str
    width: int
    height: int
    sha256: str


def detect_magic_format(raw_bytes: bytes) -> str:
    """Validate file header magic bytes against the strict PNG/JPEG/WEBP allowlist."""
    if len(raw_bytes) < 12:
        raise ImageValidationError("Image payload is too small or truncated.", status=400)
    if raw_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return "PNG"
    if raw_bytes.startswith(b"\xff\xd8\xff"):
        return "JPEG"
    if raw_bytes[:4] == b"RIFF" and raw_bytes[8:12] == b"WEBP":
        return "WEBP"
    raise ImageValidationError(
        "Unsupported image format. Only single-frame PNG, JPEG, and WEBP images are allowed.",
        status=415,
    )


def decode_base64_image(data_b64: str) -> bytes:
    """Decode base64 image string after checking encoded size limits (prevents memory blowups)."""
    cleaned = data_b64.strip()
    if "," in cleaned and cleaned.lower().startswith("data:"):
        cleaned = cleaned.split(",", 1)[1].strip()
    if len(cleaned) > MAX_BASE64_IMAGE_CHARS:
        raise ImageValidationError("Encoded image exceeds the 4 MB upload limit.", status=413)
    try:
        raw = base64.b64decode(cleaned, validate=True)
    except Exception as exc:
        raise ImageValidationError("Invalid base64 image payload.", status=400) from exc
    if len(raw) > MAX_RAW_IMAGE_BYTES:
        raise ImageValidationError("Image exceeds the 4 MB maximum raw size.", status=413)
    return raw


def validate_and_sanitize_image(
    raw_bytes: bytes,
    *,
    max_bytes: int = MAX_RAW_IMAGE_BYTES,
    max_pixels: int = MAX_IMAGE_PIXELS,
    max_dimension: int = MAX_IMAGE_DIMENSION,
) -> ValidatedImage:
    """Validate magic bytes, pixel budget, single-frame constraint, strip EXIF, and resize."""
    if not raw_bytes:
        raise ImageValidationError("Image payload is empty.", status=400)
    if len(raw_bytes) > max_bytes:
        raise ImageValidationError("Image exceeds the 4 MB maximum raw size.", status=413)

    expected_format = detect_magic_format(raw_bytes)

    previous_limit = Image.MAX_IMAGE_PIXELS
    Image.MAX_IMAGE_PIXELS = max_pixels
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(raw_bytes)) as img:
                if img.format != expected_format:
                    raise ImageValidationError(
                        "Image header does not match decoded codec.",
                        status=415,
                    )

                if getattr(img, "is_animated", False) or getattr(img, "n_frames", 1) > 1:
                    raise ImageValidationError(
                        "Animated or multi-frame images are not supported.",
                        status=415,
                    )

                width, height = img.size
                if width <= 0 or height <= 0 or (width * height) > max_pixels:
                    raise ImageValidationError(
                        f"Image dimensions exceed maximum allowed pixel count ({max_pixels}).",
                        status=400,
                    )

                img.load()
                transposed = ImageOps.exif_transpose(img)
                if transposed.width > max_dimension or transposed.height > max_dimension:
                    transposed.thumbnail((max_dimension, max_dimension), Image.Resampling.LANCZOS)

                # Strip EXIF/text metadata completely by copying raw pixel data into a clean image
                # and pad small crops to >= 280px per side for Microsoft-Decision-1.1 compatibility.
                target_mode = "RGB" if expected_format == "JPEG" else (
                    "RGBA" if transposed.mode in {"RGBA", "LA", "P"} else "RGB"
                )
                converted = transposed.convert(target_mode)
                out_w = max(converted.width, MIN_IMAGE_DIMENSION)
                out_h = max(converted.height, MIN_IMAGE_DIMENSION)
                bg = (255, 255, 255, 255) if target_mode == "RGBA" else (255, 255, 255)
                clean_img = Image.new(target_mode, (out_w, out_h), color=bg)
                offset_x = (out_w - converted.width) // 2
                offset_y = (out_h - converted.height) // 2
                clean_img.paste(converted, (offset_x, offset_y))

                out_buf = io.BytesIO()
                if expected_format == "JPEG":
                    clean_img.save(out_buf, format="JPEG", quality=88, optimize=True)
                elif expected_format == "WEBP":
                    clean_img.save(out_buf, format="WEBP", quality=88)
                else:
                    clean_img.save(out_buf, format="PNG", optimize=True)

                sanitized = out_buf.getvalue()
                if len(sanitized) > max_bytes:
                    raise ImageValidationError(
                        "Sanitized image exceeds the 4 MB size limit.",
                        status=413,
                    )

                ext, mime_type = ALLOWED_FORMATS[expected_format]
                return ValidatedImage(
                    data=sanitized,
                    format=expected_format.lower(),
                    extension=ext,
                    mime_type=mime_type,
                    width=clean_img.width,
                    height=clean_img.height,
                    sha256=hashlib.sha256(sanitized).hexdigest(),
                )
    except ImageValidationError:
        raise
    except (Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        raise ImageValidationError(
            f"Image rejected: exceeds safe pixel limit ({max_pixels}).",
            status=400,
        ) from exc
    except Exception as exc:
        raise ImageValidationError("Unable to decode image file safely.", status=400) from exc
    finally:
        Image.MAX_IMAGE_PIXELS = previous_limit
