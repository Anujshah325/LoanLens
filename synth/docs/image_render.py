"""
synth/docs/image_render.py
--------------------------
Render synthetic ReportLab PDF pages into photo/scan-degraded PNG/JPEG images and image-only PDFs
for M16 / P1-15 vision evaluation (SC-11).
"""

import io
import random
from dataclasses import asdict, dataclass

import pdfplumber
from PIL import Image, ImageEnhance, ImageFilter
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas


@dataclass(frozen=True, slots=True)
class DegradationProfile:
    """How hard scanned/photographed pages are degraded (M16 §5, EVALUATION_PLAN EV-01)."""

    name: str
    dpi: int
    max_rotation_deg: float
    blur_radius: float

    def as_dict(self) -> dict[str, object]:
        return asdict(self)


# STANDARD reproduces the original P1-15 rendering exactly, so existing datasets regenerate
# byte-for-byte. HARSH is for the stress split: lower resolution, more skew and blur, while an
# A4 page at 130 dpi still keeps min_side >= 800 px (IMAGE_MIN_SIDE_PX).
STANDARD_DEGRADATION = DegradationProfile(
    name="standard", dpi=180, max_rotation_deg=2.0, blur_radius=0.35
)
HARSH_DEGRADATION = DegradationProfile(name="harsh", dpi=130, max_rotation_deg=5.0, blur_radius=0.8)


def degrade_scan_image(
    img: Image.Image,
    rng: random.Random,
    *,
    output_format: str = "JPEG",
    blur_radius: float = 0.35,
    max_rotation_deg: float = 2.0,
) -> bytes:
    """Apply subtle scan/phone-photo degradations while keeping `min_side >= 800px`."""
    rgb = img.convert("RGB")
    angle = rng.uniform(-max_rotation_deg, max_rotation_deg)
    rotated = rgb.rotate(angle, expand=True, fillcolor=(255, 255, 255))
    if blur_radius > 0:
        rotated = rotated.filter(ImageFilter.GaussianBlur(radius=blur_radius))
    brightness = rng.uniform(0.92, 1.04)
    adjusted = ImageEnhance.Brightness(rotated).enhance(brightness)

    buf = io.BytesIO()
    if output_format.upper() == "PNG":
        adjusted.save(buf, format="PNG")
    else:
        quality = rng.randint(82, 92)
        adjusted.save(buf, format="JPEG", quality=quality)
    return buf.getvalue()


def render_pdf_to_images(
    pdf_bytes: bytes,
    rng: random.Random,
    *,
    dpi: int = 180,
    output_format: str = "JPEG",
    max_rotation_deg: float = 2.0,
    blur_radius: float = 0.35,
) -> list[bytes]:
    """Rasterize every page of a PDF and return photo/scan-degraded image bytes per page."""
    images: list[bytes] = []
    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        for page in pdf.pages:
            pil_img = page.to_image(resolution=dpi).original
            images.append(
                degrade_scan_image(
                    pil_img,
                    rng,
                    output_format=output_format,
                    blur_radius=blur_radius,
                    max_rotation_deg=max_rotation_deg,
                )
            )
    return images


def build_image_only_pdf(image_bytes_list: list[bytes]) -> bytes:
    """Wrap rasterized page images into a PDF with no extractable text layer."""
    buf = io.BytesIO()
    # invariant=1: no timestamp/random document ID, so dataset checksums are reproducible.
    c = canvas.Canvas(buf, invariant=1)
    for raw in image_bytes_list:
        with Image.open(io.BytesIO(raw)) as img:
            w_px, h_px = img.size
        # Scale cleanly to ~A4 width (595pt) preserving aspect ratio.
        page_w = 595.0
        page_h = page_w * (h_px / max(1, w_px))
        c.setPageSize((page_w, page_h))
        c.drawImage(ImageReader(io.BytesIO(raw)), 0, 0, width=page_w, height=page_h)
        c.showPage()
    c.save()
    return buf.getvalue()
