"""Media pipeline for FunPay offer images.

* Download a screenshot URL produced by Lolz checker.
* Resize to ``max_dimension`` if either side exceeds it (preserves aspect).
* Encode as JPEG (RGB).
* Iteratively lower JPEG quality until file fits under ``max_bytes``.
* Upload to FunPay through the unofficial ``/file/addOfferImage`` endpoint.

The FunPayAPI library exposes ``Account.method`` which lets us call any FunPay
endpoint while reusing the existing authenticated session, so we don't have to
re-implement cookie handling.
"""

from __future__ import annotations

import io
import logging
import random
import string
from dataclasses import dataclass

from PIL import Image
from requests_toolbelt import MultipartEncoder

logger = logging.getLogger(__name__)


@dataclass
class CompressedImage:
    data: bytes
    width: int
    height: int
    quality: int


def compress_image(
    raw: bytes,
    *,
    max_dimension: int = 4000,
    max_bytes: int = 2_000_000,
    min_quality: int = 35,
) -> CompressedImage:
    """Return a JPEG-encoded version of ``raw`` that fits in ``max_bytes``.

    Raises ``ImageTooLargeError`` if it cannot be made small enough at
    ``min_quality``.
    """
    img = Image.open(io.BytesIO(raw))
    if img.mode != "RGB":
        img = img.convert("RGB")

    if max(img.size) > max_dimension:
        ratio = max_dimension / max(img.size)
        new_size = (int(img.size[0] * ratio), int(img.size[1] * ratio))
        img = img.resize(new_size, Image.LANCZOS)

    quality = 92
    while quality >= min_quality:
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=quality, optimize=True, progressive=True)
        size = buf.tell()
        if size <= max_bytes:
            return CompressedImage(buf.getvalue(), img.size[0], img.size[1], quality)
        quality -= 7

    raise ImageTooLargeError(
        f"Image still {size} bytes (>{max_bytes}) at quality={min_quality}"
    )


def upload_offer_image(account, image_bytes: bytes) -> int:
    """POST a JPEG to ``file/addOfferImage`` and return the FunPay image id.

    ``account`` is a ready FunPayAPI :class:`Account` (post ``.get()`` call).
    """
    fields = {
        "file": ("offer_image.jpg", image_bytes, "image/jpeg"),
        "file_id": "0",
    }
    boundary = "----WebKitFormBoundary" + "".join(
        random.sample(string.ascii_letters + string.digits, 16)
    )
    encoder = MultipartEncoder(fields=fields, boundary=boundary)
    headers = {
        "accept": "*/*",
        "x-requested-with": "XMLHttpRequest",
        "content-type": encoder.content_type,
    }
    response = account.method("post", "file/addOfferImage", headers, encoder, raise_not_200=True)
    payload = response.json()
    file_id = payload.get("fileId") or payload.get("file_id")
    if not file_id:
        raise FunPayImageUploadError(f"No fileId in response: {payload!r}")
    return int(file_id)


class ImageTooLargeError(RuntimeError):
    pass


class FunPayImageUploadError(RuntimeError):
    pass
