# HDR export formats

Select an export format in the right panel, then press **Export**. The choice applies to the entire queue, works with either processing algorithm, and is saved in presets. Old presets default to JPEG XR. Export format changes do not invalidate the generated HDR preview.

**Export JSON** is unchecked by default. Check it to write a settings/metadata JSON beside each exported image. This option applies to all four formats, is saved with presets and is preserved across algorithm presets/reset. Older presets without this option also default to no JSON. Changing this option does not invalidate the preview. Saving a preset with **Save preset** remains a separate explicit action.

| Format | Extension | Encoding | Verification |
| --- | --- | --- | --- |
| JPEG XR | `.jxr` | Linear scRGB FP16 RGBA, 1 = 80 nit | Exact FP16 decoded samples |
| AVIF | `.avif` | 12-bit BT.2020/PQ, full-range YUV 4:4:4, quality 95, speed 6 | Decode, dimensions, dtype and finite pixels |
| Ultra HDR JPEG | `.jpg` | BT.2020 HDR intent plus an automatically tone-mapped SDR JPEG and full-resolution multichannel HDR gain map; base/gain quality 95 | Recognized Ultra HDR, SDR base/gain-map/metadata extraction, HDR decode, dimensions and finite pixels |
| JPEG XL | `.jxl` | 16-bit BT.2020/PQ, lossless compression, effort 7, container enabled | Exact decoded PQ integer samples |

AVIF and JPEG XL use absolute ST 2084 PQ luminance. Conversion transforms linear BT.709/scRGB into linear BT.2020 before clipping, preserving representable wide-gamut colors even when scRGB has negative components. These three new formats clip BT.2020 channels to 0–10000 nit; JXR retains the original signed FP16 scRGB range. Ultra HDR linear encoder input is scaled so 1 = 203 nit, as required by imagecodecs/libultrahdr.

Lossless JPEG XL here means the converted 16-bit PQ samples are preserved exactly. It does not mean every original floating-point scRGB value survives the color conversion and quantization. AVIF and Ultra HDR use lossy coding; decode verification is not a pixel-exact quality guarantee. Ultra HDR's legacy JPEG view is intentionally SDR; an HDR-aware viewer applies the gain map. The internal processed preview continues to show the algorithm output before export compression.

## Dimensions, resources and files

No format resizes, crops or pads the source. The pinned Ultra HDR library accepts 8–8192 pixels in each dimension. AVIF dimensions are limited to 65536 per side, in addition to the application's total pixel and memory checks. Unsupported Ultra HDR dimensions fail before image decoding/inference. Large encodes have a RAM/commit preflight; codecs still allocate full-size native buffers and memory needs vary with content.

All formats share same-directory staging, atomic publication, collision suffixes and cancellation cleanup. An existing image is never replaced. When Export JSON is enabled, metadata records the algorithm, both parameter sets, format, version and original image statistics. Original statistics describe the pre-compression scRGB image. JXR retains its existing `name_HDR.settings.json` convention; the new formats use `name_HDR.avif.settings.json`, `name_HDR.jpg.settings.json` and `name_HDR.jxl.settings.json` so equal stems in different formats do not collide. Optional sidecars are best-effort and failures are reported with the result.

The existing pinned `imagecodecs==2026.10.10` Windows wheel supplies the codecs. No external executable, automatic downloader or additional application dependency is introduced. Rendering support depends on the viewer; exporting a valid HDR file does not establish its physical appearance on a particular display.

## Encoding references

- [imagecodecs AVIF adapter](https://github.com/cgohlke/imagecodecs/blob/master/imagecodecs/_avif.pyx)
- [imagecodecs Ultra HDR adapter and 203 nit input convention](https://github.com/cgohlke/imagecodecs/blob/master/imagecodecs/_ultrahdr.pyx)
- [libultrahdr reference implementation](https://github.com/google/libultrahdr)
- [imagecodecs JPEG XL adapter](https://github.com/cgohlke/imagecodecs/blob/master/imagecodecs/_jpegxl.pyx)
- [libjxl image metadata and intensity target](https://libjxl.github.io/libjxl/api_metadata.html)
