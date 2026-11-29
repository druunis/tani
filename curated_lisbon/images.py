from io import BytesIO

from PIL import Image, ImageOps


def prepare_photo(data):
    """Normalize orientation and size while preserving the seller's image."""
    with Image.open(BytesIO(data)) as source:
        if source.width * source.height > 24_000_000:
            raise ValueError("Photo exceeds pixel limit")
        image = ImageOps.exif_transpose(source).convert("RGB")
        image.thumbnail((1600, 1600), Image.Resampling.LANCZOS)
        output = BytesIO()
        image.save(output, "JPEG", quality=92)
        return output.getvalue()
