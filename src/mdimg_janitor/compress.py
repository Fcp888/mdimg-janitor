"""Optional encoders, loaded only for the compress command."""

import io
import os
import subprocess
from pathlib import Path


def pillow_encode(path: Path, quality: int, width: int | None) -> bytes:
    from PIL import Image, ImageOps

    with Image.open(path) as source:
        if source.format not in ("JPEG", "PNG") or getattr(source, "is_animated", False):
            raise ValueError("Expected a still PNG or JPEG")
        image = ImageOps.exif_transpose(source)
        if width and image.width > width:
            image.thumbnail((width, image.height), Image.Resampling.LANCZOS)
        output = io.BytesIO()
        image.save(output, "WEBP", quality=quality, icc_profile=image.info.get("icc_profile", b""))
        return output.getvalue()


def encoder():
    try:
        from PIL import features
        if features.check("webp"):
            return "Pillow", pillow_encode
    except ImportError:
        pass
    # Search PATH explicitly to avoid running an executable from a vault on Windows.
    for folder in os.get_exec_path():
        if not os.path.isabs(folder):
            continue
        exe = Path(folder) / ("cwebp.exe" if os.name == "nt" else "cwebp")
        if exe.is_file() and os.access(exe, os.X_OK):
            return "cwebp", cwebp_encoder(exe)
    raise ValueError('WebP encoder missing. Install with pip install ".[compress]" or put cwebp on PATH.')


def cwebp_encoder(exe):
    def encode(path, quality, width):
        args = [str(exe), "-quiet", "-q", str(quality)]
        if width:
            args.extend(["-resize", str(width), "0"])
        result = subprocess.run([*args, str(path), "-o", "-"], capture_output=True, timeout=120)
        if result.returncode:
            raise ValueError(result.stderr.decode("utf-8", "replace").strip() or "cwebp failed")
        return result.stdout
    return encode
