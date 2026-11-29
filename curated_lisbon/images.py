from io import BytesIO

from PIL import Image, ImageChops, ImageDraw, ImageOps, ImageStat


def load_photo(data):
    with Image.open(BytesIO(data)) as source:
        if source.width * source.height > 24_000_000:
            raise ValueError("Photo exceeds pixel limit")
        image = ImageOps.exif_transpose(source).convert("RGB")
        image.thumbnail((1600, 1600), Image.Resampling.LANCZOS)
        return image


def jpeg(image):
    output = BytesIO()
    image.save(output, "JPEG", quality=92)
    return output.getvalue()


def prepare_photo(data):
    """Normalize orientation and size while preserving the seller's image."""
    return jpeg(load_photo(data))


def product_photo(data):
    """Edit a product with a separable, nearly uniform background."""
    image = load_photo(data)
    sample = image.copy()
    sample.thumbnail((400, 400), Image.Resampling.LANCZOS)
    width, height = sample.size
    if min(width, height) < 20:
        return None
    corners = [(0, 0), (width - 1, 0), (0, height - 1), (width - 1, height - 1)]
    background = sample.getpixel(corners[0])
    if any(max(abs(a - b) for a, b in zip(background, sample.getpixel(point))) > 18
           for point in corners):
        return None
    difference = ImageChops.difference(sample, Image.new("RGB", sample.size, background))
    red, green, blue = difference.split()
    mask = ImageChops.lighter(ImageChops.lighter(red, green), blue).point(
        lambda value: 0 if value <= 24 else 255
    )
    for point in corners:
        if mask.getpixel(point) == 0:
            ImageDraw.floodfill(mask, point, 128)
    foreground = mask.point(lambda value: 0 if value == 128 else 255)
    bounds = foreground.getbbox()
    fraction = ImageStat.Stat(foreground).mean[0] / 255
    if not bounds or not 0.12 <= fraction <= 0.82:
        return None
    left, top, right, bottom = bounds
    if left <= 1 or top <= 1 or right >= width - 1 or bottom >= height - 1:
        return None
    foreground = foreground.resize(image.size, Image.Resampling.NEAREST)
    # Limit exposure adjustment and keep the same gain across RGB channels.
    light = ImageStat.Stat(image.convert("L"), foreground).median[0]
    brightest = max(channel[1] for channel in ImageStat.Stat(image, foreground).extrema)
    gain = min(1.12, max(1.0, 125 / max(light, 1)), 255 / max(brightest, 1))
    corrected = image.point(lambda value: round(value * gain))
    neutral = Image.new("RGB", image.size, (240, 240, 240))
    return jpeg(Image.composite(corrected, neutral, foreground))


def edit_photo(data, operation):
    image = load_photo(data)
    if operation == "light":
        # Lift shadows and midtones while tapering the lift near white.
        image = image.point(lambda value: round(value + 0.55 * value * (1 - value / 255) ** 2))
    elif operation == "crop":
        width, height = image.size
        crop_width = min(width, max(1, height * 4 // 5))
        crop_height = min(height, max(1, width * 5 // 4))
        left, top = (width - crop_width) // 2, (height - crop_height) // 2
        image = image.crop((left, top, left + crop_width, top + crop_height))
    elif operation == "rotate":
        image = image.transpose(Image.Transpose.ROTATE_270)
    else:
        raise ValueError("Unknown photo edit")
    return jpeg(image)
