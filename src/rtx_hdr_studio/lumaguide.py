"""Inverse tone mapping: expand display-referred SDR into absolute-luminance HDR.

The model is deliberately simple and predictable:

1. A highlight driver mixes luminance and max(R, G, B) so that clipped
   colored highlights expand as well as neutral ones.
2. An edge-aware base layer (self-guided filter in the log domain, computed at
   a fixed low resolution) smooths that driver. Gain is computed from a blend
   of the per-pixel driver and the base layer, so expansion follows objects
   instead of amplifying noise and 8-bit contours.
3. The expansion curve is identity below the highlight knee and rises with a
   C1-continuous power term to the requested peak at SDR white.
4. Gain is applied as a scalar per pixel (hue preserving), saturation is
   adjusted, and the result is soft clipped against the peak on max(R, G, B).
"""

from __future__ import annotations

import numpy as np
from PIL import Image

from .color import LUMA_709, srgb_to_linear
from .settings import LumaGuideSettings as Params

BASE_RESOLUTION = 480


PRESETS: dict[str, Params] = {
    "Natural": Params(),
    "Vivid": Params(
        peak_nits=1000, highlight_start=0.55, curve=2.0, saturation=1.08, highlight_saturation=1.25
    ),
    "Bright": Params(
        peak_nits=1600, paper_white=240, highlight_start=0.5, curve=1.8, highlight_saturation=1.15
    ),
    "Subtle": Params(peak_nits=600, highlight_start=0.72, curve=2.8, highlight_saturation=1.0),
}


def _box1d(a: np.ndarray, r: int, axis: int) -> np.ndarray:
    a = np.moveaxis(a, axis, -1)
    pad = [(0, 0)] * (a.ndim - 1) + [(r + 1, r)]
    c = np.cumsum(np.pad(a, pad, mode="edge"), axis=-1, dtype=np.float64)
    out = (c[..., 2 * r + 1 :] - c[..., : -2 * r - 1]) / (2 * r + 1)
    return np.moveaxis(out.astype(np.float32), -1, axis)


def box_filter(a: np.ndarray, r: int) -> np.ndarray:
    return _box1d(_box1d(a, r, 0), r, 1)


def guided_filter(i: np.ndarray, r: int, eps: float) -> np.ndarray:
    mean = box_filter(i, r)
    var = box_filter(i * i, r) - mean * mean
    a = var / (var + eps)
    b = mean - a * mean
    return box_filter(a, r) * i + box_filter(b, r)


def _resize_f(a: np.ndarray, size: tuple[int, int], resample) -> np.ndarray:
    return np.asarray(
        Image.fromarray(np.ascontiguousarray(a, dtype=np.float32)).resize(size, resample),
        dtype=np.float32,
    )


def local_base(driver: np.ndarray) -> np.ndarray:
    """Edge-aware low-frequency version of the driver, resolution independent."""
    h, w = driver.shape
    scale = min(1.0, BASE_RESOLUTION / max(h, w))
    sw, sh = max(1, round(w * scale)), max(1, round(h * scale))
    small = _resize_f(driver, (sw, sh), Image.Resampling.BOX) if scale < 1 else driver
    logd = np.log2(np.maximum(small, 1e-4))
    r = max(2, round(max(sw, sh) / 48))
    base = guided_filter(guided_filter(logd, r, 0.25), max(1, r // 2), 0.1)
    if scale < 1:
        base = _resize_f(base, (w, h), Image.Resampling.BILINEAR)
    return np.exp2(base)


def expansion_curve(d: np.ndarray, p: Params) -> np.ndarray:
    """Map SDR-relative level (1 = SDR white) to HDR level relative to paper white."""
    k = float(srgb_to_linear(p.highlight_start))
    t = np.maximum(d - k, 0.0) / max(1.0 - k, 1e-3)
    return d + np.float32(p.ratio - 1.0) * np.power(t, np.float32(p.curve))


def _soft_clip(x: np.ndarray, limit: float) -> np.ndarray:
    a = 0.8 * limit
    s = limit - a
    over = x > a
    y = x.copy()
    y[over] = a + s * (1.0 - np.exp(-(x[over] - a) / s))
    return y


def expand(lin: np.ndarray, p: Params, *, base: np.ndarray | None = None) -> np.ndarray:
    """Linear BT.709 SDR in [0, 1] -> absolute luminance in nits (BT.709 primaries)."""
    rgb = lin if p.exposure == 0 else lin * np.float32(2.0**p.exposure)
    y = rgb @ LUMA_709
    driver = 0.5 * y + 0.5 * rgb.max(axis=2)

    s = float(np.clip(p.smoothing, 0.0, 1.0))
    if s > 0:
        if base is None:
            base = local_base(driver)
        d = np.power(np.maximum(driver, 1e-6), 1.0 - s) * np.power(base, s)
    else:
        d = driver
    gain = expansion_curve(d, p) / np.maximum(d, 1e-6)

    out = rgb * gain[..., None]
    y_out = y * gain

    w = np.clip((gain - 1.0) / max(p.ratio - 1.0, 1e-3), 0.0, 1.0)
    sat = np.float32(p.saturation) * (1.0 + np.float32(p.highlight_saturation - 1.0) * w)
    if p.saturation != 1.0 or p.highlight_saturation != 1.0:
        out -= y_out[..., None]
        out *= sat[..., None]
        out += y_out[..., None]
        np.maximum(out, 0.0, out=out)

    m = out.max(axis=2)
    clipped = _soft_clip(m, p.ratio)
    out *= (clipped / np.maximum(m, 1e-6))[..., None]
    out *= np.float32(p.paper_white)
    return out
