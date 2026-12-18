"""HDR encoders with decode verification and collision-safe publication."""

import os
import tempfile
from pathlib import Path

import imagecodecs
import numpy as np

from .color import BT2020_TO_709
from .job_cache import staging_prefix
from .resources import empty_image, release_image, require_memory, strip_rows

FORMATS = {
    "jxr": ("JPEG XR · scRGB FP16", ".jxr", "linear scRGB FP16 RGBA JPEG XR"),
    "avif": ("AVIF · HDR PQ 12-bit", ".avif", "BT.2020 PQ 12-bit AVIF"),
    "ultrahdr": ("Ultra HDR JPEG", ".jpg", "Ultra HDR JPEG with HDR gain map"),
    "jxl": ("JPEG XL · HDR PQ 16-bit", ".jxl", "BT.2020 PQ 16-bit lossless JPEG XL"),
}
BT709_TO_2020 = np.linalg.inv(BT2020_TO_709)


def nits_to_pq(nits):
    """ST 2084 OETF: absolute 0..10000 nit RGB -> 0..1 PQ."""
    p = (np.clip(nits, 0, 10000) / 10000) ** (2610 / 16384)
    return ((3424 / 4096 + (2413 / 128) * p) / (1 + (2392 / 128) * p)) ** (2523 / 32)


def check_export_size(format, width, height):
    if format not in FORMATS:
        raise ValueError("Unknown export format.")
    # The pinned libultrahdr build accepts 8..8192 pixels per dimension.
    # Do not silently resize or pad the user's image to satisfy a codec.
    if format == "ultrahdr" and (
        min(width, height) < 8 or max(width, height) > 8192 or width * height * 8 > 2**31 - 1
    ):
        raise ValueError(
            "Ultra HDR requires dimensions 8..8192; choose another format for this image."
        )
    if format == "avif" and max(width, height) > 65536:
        raise ValueError("AVIF requires dimensions no larger than 65536.")


def write_hdr(path, scrgb, format, *, staging_tag=None, trusted_range=False):
    if format == "jxr":
        return write_jxr(path, scrgb, staging_tag=staging_tag, trusted_range=trusted_range)
    if scrgb.ndim != 3 or scrgb.shape[2] != 3 or 0 in scrgb.shape:
        raise ValueError("Export requires a non-empty H x W x 3 linear scRGB array.")
    height, width = scrgb.shape[:2]
    check_export_size(format, width, height)
    staging_prefix(staging_tag)
    codec_name = {"avif": "AVIF", "jxl": "JPEGXL", "ultrahdr": "ULTRAHDR"}[format]
    if not getattr(imagecodecs, codec_name).available:
        raise RuntimeError(
            f"{codec_name} encoder unavailable; install the pinned imagecodecs wheel."
        )
    require_memory(width * height * 64, f"{codec_name} encoding and verification")
    rgba = format == "ultrahdr"
    encoded = empty_image((height, width, 4 if rgba else 3), np.float16 if rgba else np.uint16)
    decoded = None
    rows = strip_rows(width)
    try:
        for y in range(0, height, rows):
            strip = scrgb[y : y + rows]
            if not np.isfinite(strip).all():
                raise ValueError("HDR export requires finite RGB samples.")
            # Convert before clipping: negative scRGB can be valid BT.2020 colors.
            nits = np.clip((strip.astype(np.float64) @ BT709_TO_2020.T) * 80, 0, 10000)
            if rgba:
                encoded[y : y + rows, :, :3] = nits / 203
                encoded[y : y + rows, :, 3] = 1
            else:
                codes = 4095 if format == "avif" else 65535
                encoded[y : y + rows] = np.rint(nits_to_pq(nits) * codes).astype(np.uint16)
        if format == "avif":
            blob = imagecodecs.avif_encode(
                encoded,
                level=95,
                speed=6,
                bitspersample=12,
                pixelformat="YUV444",
                primaries=9,
                transfer=16,
                matrix=9,
                numthreads=2,
            )
            decoded = imagecodecs.avif_decode(blob, numthreads=2)
        elif format == "jxl":
            blob = imagecodecs.jpegxl_encode(
                encoded,
                lossless=True,
                effort=7,
                primaries=9,
                transfer=16,
                usecontainer=True,
                numthreads=2,
            )
            decoded = imagecodecs.jpegxl_decode(blob, numthreads=2)
        else:
            blob = imagecodecs.ultrahdr_encode(
                encoded,
                level=95,
                gainmap_level=95,
                scale=1,
                multichannel=True,
                gamut=imagecodecs.ULTRAHDR.CG.BT_2100,
                transfer=imagecodecs.ULTRAHDR.CT.LINEAR,
            )
            if not imagecodecs.ultrahdr_check(blob):
                raise RuntimeError("Ultra HDR gain-map verification failed.")
            base, gain, metadata = imagecodecs.ultrahdr_decode_jpeg(blob)
            if not base or not gain or not metadata:
                raise RuntimeError("Ultra HDR is missing its SDR base or HDR gain map.")
            decoded = imagecodecs.ultrahdr_decode(blob, dtype=np.float16)
        if decoded.shape != encoded.shape or decoded.dtype != encoded.dtype:
            raise RuntimeError(f"{codec_name} verification failed; no output was published.")
        for y in range(0, height, rows):
            strip = decoded[y : y + rows]
            if not np.isfinite(strip).all():
                raise RuntimeError(f"{codec_name} verification found non-finite pixels.")
            if format == "jxl" and not np.array_equal(strip, encoded[y : y + rows]):
                raise RuntimeError("JPEG XL lossless verification failed.")
        return _publish(Path(path), blob, staging_tag)
    finally:
        release_image(encoded)
        release_image(decoded)


def write_jxr(
    path: Path, scrgb: np.ndarray, *, staging_tag: str | None = None, trusted_range=False
) -> Path:
    """Keep original dimensions and every FP16 sample; never replace an existing file.

    ``trusted_range`` skips the full-size finite/range pre-scan for producers that
    are bounded by construction (the TrueHDR PQ table is finite and |scRGB| < 300).
    ``staging_tag`` names the temporary file so the parent can remove it if the
    worker is terminated before publication.
    """
    if scrgb.ndim != 3 or scrgb.shape[2] != 3 or 0 in scrgb.shape:
        raise ValueError("Export requires a non-empty H x W x 3 linear scRGB array.")
    staging_prefix(staging_tag)
    rows = strip_rows(scrgb.shape[1])
    if not trusted_range:
        for y in range(0, len(scrgb), rows):
            pixels = scrgb[y : y + rows]
            if not np.isfinite(pixels).all() or np.max(np.abs(pixels)) > np.finfo(np.float16).max:
                raise ValueError("Image contains non-finite or out-of-range FP16 values.")
    # The codec still uses a whole compressed blob. Reserve worst-case payload
    # headroom instead of assuming that a low-detail test image compresses well.
    require_memory(scrgb.shape[0] * scrgb.shape[1] * 8, "JPEG XR encoding")
    rgba = empty_image((*scrgb.shape[:2], 4), np.float16)
    decoded = None
    try:
        for y in range(0, len(scrgb), rows):
            rgba[y : y + rows, :, :3] = scrgb[y : y + rows]
            rgba[y : y + rows, :, 3] = 1
        blob = imagecodecs.jpegxr_encode(rgba, level=1.0, hasalpha=True)
        decoded = empty_image(rgba.shape, np.float16)
        restored = imagecodecs.jpegxr_decode(blob, out=decoded)
        if restored.dtype != np.float16 or restored.shape != rgba.shape:
            raise RuntimeError("JPEG XR verification failed; no output was published.")
        for y in range(0, len(rgba), rows):
            if not np.array_equal(restored[y : y + rows], rgba[y : y + rows]):
                raise RuntimeError("JPEG XR verification failed; no output was published.")
        del restored
    finally:
        release_image(decoded)
        release_image(rgba)
    return _publish(Path(path), blob, staging_tag)


def _publish(path, blob, staging_tag):
    prefix = staging_prefix(staging_tag)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=prefix, dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(blob)
            stream.flush()
            os.fsync(stream.fileno())
        for index in range(10_000):
            candidate = path if index == 0 else path.with_stem(f"{path.stem}_{index + 1}")
            try:
                # Windows rename is atomic and refuses existing destinations;
                # this also works on removable filesystems without hard links.
                if os.name == "nt":
                    os.rename(temporary, candidate)
                else:
                    os.link(temporary, candidate)
                return candidate
            except FileExistsError:
                continue
        raise RuntimeError("Too many filename collisions. Choose a different output directory.")
    finally:
        Path(temporary).unlink(missing_ok=True)
