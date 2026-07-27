from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
from dataclasses import dataclass
from pathlib import Path

from openai import OpenAI
from PIL import Image, ImageOps

logger = logging.getLogger("orivela.processing")

try:
    from pillow_heif import register_heif_opener

    register_heif_opener()
except ImportError:
    register_heif_opener = None

try:
    import rawpy
except ImportError:
    rawpy = None


SUPPORTED_EXTENSIONS = {
    ".jpg",
    ".jpeg",
    ".png",
    ".webp",
    ".heic",
    ".heif",
    ".tif",
    ".tiff",
    ".dng",
    ".cr2",
    ".cr3",
    ".nef",
    ".arw",
    ".rw2",
    ".orf",
    ".raf",
}

RAW_EXTENSIONS = {
    ".dng",
    ".cr2",
    ".cr3",
    ".nef",
    ".arw",
    ".rw2",
    ".orf",
    ".raf",
}

SUPPORTED_MIME_TYPES = {
    "image/jpeg",
    "image/png",
    "image/webp",
    "image/heic",
    "image/heif",
    "image/tiff",
    "image/x-adobe-dng",
    "image/x-canon-cr2",
    "image/x-canon-cr3",
    "image/x-nikon-nef",
    "image/x-sony-arw",
}

STYLE_PROMPTS = {
    "canon": """
Apply a polished Canon G7X social-media flash look to this exact photograph:
clean bright tones, a tasteful direct on-camera flash effect, glossy highlights,
fresh natural skin, crisp whites, vivid but realistic colors, and a premium
Pinterest/TikTok compact-camera finish. Keep the result photographic and refined,
not overexposed and not orange.
""",
    "signature": """
Apply the ORIVELA Signature editorial grade to this exact photograph: soft
magazine light, refined cream and chocolate tones, natural luminous skin,
controlled contrast, clean color separation, and rich premium depth. The result
should feel cohesive, expensive, elegant, and realistic.
""",
    "silk": """
Apply the ORIVELA Silk grade to this exact photograph: soft diffused light,
milky pearl tones, airy highlights, gentle low contrast, delicate natural skin
luminosity, and a light elegant finish. Keep detail and realism; do not make the
image washed out.
""",
    "film": """
Apply a refined 35 mm film treatment to this exact photograph: softly muted warm
tones, subtle organic grain, gentle highlight halation, slightly lifted blacks,
and tasteful analog character. Preserve realistic skin and fine detail; avoid
heavy filters, scratches, borders, dates, or fake text.
""",
    "golden": """
Apply a natural golden-hour treatment to this exact photograph: soft honey-gold
sunlight, warm rim light and highlights, gentle sunset glow, luminous natural
skin, and balanced shadows. Keep whites and skin believable; avoid an excessive
orange cast or artificial sun flares.
""",
    "oldmoney": """
Apply a restrained Old Money editorial grade to this exact photograph: deep
beige and brown tones, dignified shadows, soft controlled contrast, delicate
matte texture, and understated quiet-luxury atmosphere. Keep skin natural and
the image elegant, not dark, muddy, or orange.
""",
    "business": """
Apply a clean professional business portrait treatment to this exact photograph:
neutral accurate color, natural skin tone, even polished light, controlled
contrast, crisp detail, and a confident premium editorial finish suitable for a
resume or professional profile. Keep the result realistic and not over-retouched.
""",
}

IDENTITY_RULES = """
This is a strict photo edit, not a re-creation. Preserve the person's identity,
face shape, facial features, expression, apparent age, skin texture, hairstyle,
body shape and proportions exactly. Preserve pose, hands, clothing, accessories,
camera angle, crop, perspective, background, objects, logos, and any existing
text. Do not add or remove people or objects. Do not reshape the face or body.
Change only lighting, color grading, tonal balance, and very delicate temporary
skin cleanup. The final image must still look like the same original photograph.
""".strip()


@dataclass(frozen=True)
class ProcessingConfig:
    api_key: str
    model: str = "gpt-image-2"
    quality: str = "medium"
    input_max_edge: int = 2048
    output_long_edge: int = 1536
    output_compression: int = 95
    timeout_seconds: float = 600.0
    max_retries: int = 2

    def validate(self) -> None:
        if not self.api_key:
            raise ValueError("OPENAI_API_KEY is empty.")
        if not self.model:
            raise ValueError("OPENAI_IMAGE_MODEL is empty.")
        if self.quality not in {"low", "medium", "high", "auto"}:
            raise ValueError("OPENAI_IMAGE_QUALITY must be low, medium, high, or auto.")
        if not 512 <= self.input_max_edge <= 8192:
            raise ValueError("OPENAI_INPUT_MAX_EDGE must be between 512 and 8192.")
        if not 512 <= self.output_long_edge <= 3840:
            raise ValueError("OPENAI_OUTPUT_LONG_EDGE must be between 512 and 3840.")
        if not 0 <= self.output_compression <= 100:
            raise ValueError("OPENAI_OUTPUT_COMPRESSION must be between 0 and 100.")
        if not 30 <= self.timeout_seconds <= 1800:
            raise ValueError("OPENAI_TIMEOUT_SECONDS must be between 30 and 1800.")
        if not 0 <= self.max_retries <= 5:
            raise ValueError("OPENAI_MAX_RETRIES must be between 0 and 5.")


def is_supported_document(
    file_name: str | None,
    mime_type: str | None,
) -> bool:
    suffix = Path(file_name or "").suffix.lower()
    normalized_mime = (mime_type or "").lower()
    return suffix in SUPPORTED_EXTENSIONS or normalized_mime in SUPPORTED_MIME_TYPES


def original_suffix(file_name: str | None, fallback: str = ".jpg") -> str:
    suffix = Path(file_name or "").suffix.lower()
    return suffix if suffix in SUPPORTED_EXTENSIONS else fallback


def build_prompt(style_key: str, wishes: str) -> str:
    style_prompt = STYLE_PROMPTS.get(style_key)
    if style_prompt is None:
        raise ValueError(f"Unknown ORIVELA style: {style_key}")
    clean_wishes = " ".join((wishes or "").split())[:1500]
    wishes_part = (
        "\nClient preferences, apply only when compatible with all preservation "
        f"rules: {clean_wishes}"
        if clean_wishes and clean_wishes != "Без особых пожеланий"
        else ""
    )
    return (
        f"{IDENTITY_RULES}\n\n"
        f"Requested ORIVELA style:\n{style_prompt.strip()}"
        f"{wishes_part}\n\n"
        "Return one finished, photorealistic edited photograph only. "
        "Do not create a before/after collage, frame, caption, watermark, or text."
    )


def _round_to_multiple(value: float, multiple: int = 16) -> int:
    return max(multiple, round(value / multiple) * multiple)


def output_size_for(
    width: int,
    height: int,
    long_edge: int = 1536,
) -> str:
    if width <= 0 or height <= 0:
        raise ValueError("Image dimensions must be positive.")

    long_edge = min(3840, max(512, _round_to_multiple(long_edge)))
    ratio = width / height
    ratio = min(3.0, max(1 / 3, ratio))

    if ratio >= 1:
        output_width = long_edge
        output_height = _round_to_multiple(long_edge / ratio)
    else:
        output_height = long_edge
        output_width = _round_to_multiple(long_edge * ratio)

    output_width = min(3840, max(512, output_width))
    output_height = min(3840, max(512, output_height))
    return f"{output_width}x{output_height}"


def _open_source_image(source_path: Path) -> Image.Image:
    suffix = source_path.suffix.lower()
    if suffix in RAW_EXTENSIONS:
        if rawpy is None:
            raise RuntimeError(
                "RAW support is unavailable. Install the rawpy dependency."
            )
        with rawpy.imread(str(source_path)) as raw:
            rgb = raw.postprocess(
                use_camera_wb=True,
                no_auto_bright=False,
                output_bps=8,
            )
        return Image.fromarray(rgb)

    if suffix in {".heic", ".heif"} and register_heif_opener is None:
        raise RuntimeError(
            "HEIC support is unavailable. Install the pillow-heif dependency."
        )
    image = Image.open(source_path)
    image.load()
    return image


def prepare_input_image(
    source_path: Path,
    prepared_path: Path,
    max_edge: int,
) -> tuple[int, int]:
    image = _open_source_image(source_path)
    try:
        image = ImageOps.exif_transpose(image)
        if image.mode in {"RGBA", "LA"}:
            rgba = image.convert("RGBA")
            background = Image.new("RGBA", rgba.size, "white")
            image = Image.alpha_composite(background, rgba).convert("RGB")
        else:
            image = image.convert("RGB")

        if max(image.size) > max_edge:
            image.thumbnail((max_edge, max_edge), Image.Resampling.LANCZOS)

        prepared_path.parent.mkdir(parents=True, exist_ok=True)
        image.save(
            prepared_path,
            format="JPEG",
            quality=95,
            optimize=True,
            subsampling=0,
        )
        return image.size
    finally:
        image.close()


def validate_generated_image(path: Path) -> None:
    if not path.exists() or path.stat().st_size == 0:
        raise RuntimeError("OpenAI returned an empty image.")
    with Image.open(path) as image:
        image.verify()


class ImageProcessor:
    def __init__(self, config: ProcessingConfig) -> None:
        config.validate()
        self.config = config
        self.client = OpenAI(
            api_key=config.api_key,
            timeout=config.timeout_seconds,
            max_retries=config.max_retries,
        )

    async def process_file(
        self,
        *,
        source_path: Path,
        output_path: Path,
        style_key: str,
        wishes: str,
        user_id: int,
    ) -> Path:
        prepared_path = output_path.with_name(f"{output_path.stem}_input.jpg")
        try:
            width, height = await asyncio.to_thread(
                prepare_input_image,
                source_path,
                prepared_path,
                self.config.input_max_edge,
            )
            size = output_size_for(
                width,
                height,
                self.config.output_long_edge,
            )
            prompt = build_prompt(style_key, wishes)
            image_bytes = await asyncio.to_thread(
                self._edit_image,
                prepared_path,
                prompt,
                size,
                user_id,
            )
            output_path.parent.mkdir(parents=True, exist_ok=True)
            output_path.write_bytes(image_bytes)
            await asyncio.to_thread(validate_generated_image, output_path)
            return output_path
        finally:
            prepared_path.unlink(missing_ok=True)

    def _edit_image(
        self,
        prepared_path: Path,
        prompt: str,
        size: str,
        user_id: int,
    ) -> bytes:
        anonymized_user = hashlib.sha256(str(user_id).encode("utf-8")).hexdigest()[:32]
        logger.info(
            "Sending image edit to OpenAI: model=%s quality=%s size=%s",
            self.config.model,
            self.config.quality,
            size,
        )
        with prepared_path.open("rb") as image_file:
            result = self.client.images.edit(
                model=self.config.model,
                image=image_file,
                prompt=prompt,
                size=size,
                quality=self.config.quality,
                output_format="jpeg",
                output_compression=self.config.output_compression,
                user=anonymized_user,
            )

        if not result.data or not result.data[0].b64_json:
            raise RuntimeError("OpenAI did not return image data.")
        return base64.b64decode(result.data[0].b64_json, validate=True)

    def close(self) -> None:
        self.client.close()


def safe_error_message(exc: BaseException, limit: int = 500) -> str:
    message = " ".join(str(exc).split())
    if not message:
        message = exc.__class__.__name__
    return f"{exc.__class__.__name__}: {message}"[:limit]
