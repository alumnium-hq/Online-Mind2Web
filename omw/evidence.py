"""Verify compressed screenshots separately from WebJudge's decoding limits."""

from pathlib import Path

from PIL import Image, PngImagePlugin

from .core import InfrastructureError

JPEG_MAX_DIMENSION = 65_500


def verify_screenshot(path):
    path = Path(path)
    try:
        # PNG verification reads chunk checksums without decoding pixels. The
        # PNG-specific reader avoids Image.open's pixel-allocation guard here;
        # keep that guard unchanged for actual image decoding by WebJudge.
        with PngImagePlugin.PngImageFile(path) as image:
            size = image.size
            image.verify()
        return size
    except (OSError, SyntaxError, ValueError) as error:
        raise InfrastructureError("invalid_artifact", f"Invalid PNG screenshot {path}: {error}") from error


def validate_judge_images(paths):
    for path in paths:
        width, height = verify_screenshot(path)
        if width > JPEG_MAX_DIMENSION or height > JPEG_MAX_DIMENSION:
            raise InfrastructureError("evaluation_limit", f"Screenshot {path} is {width} × {height}; "
                f"pinned WebJudge's JPEG encoder supports at most {JPEG_MAX_DIMENSION:,} pixels per dimension. "
                "Browser evidence is preserved; no image was cropped or resized.")
        if Image.MAX_IMAGE_PIXELS and width * height > 2 * Image.MAX_IMAGE_PIXELS:
            raise InfrastructureError("evaluation_limit", f"Screenshot {path} contains {width * height:,} pixels; "
                f"WebJudge's Pillow decoder supports at most {2 * Image.MAX_IMAGE_PIXELS:,}. "
                "Browser evidence is preserved; no image was cropped or resized.")
