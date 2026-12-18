# HDR algorithms

Choose **NVIDIA TrueHDR** or **LumaGuide (CPU)** above the preset selector. Switching retains each algorithm's parameter values. Reset and built-in presets affect the selected algorithm. Saved presets include both parameter sets and the algorithm selection; older presets without an algorithm field still select NVIDIA.

Both algorithms use the same input color management, alpha background, input transfer choice, native HDR preview and full-resolution exports: JPEG XR, HDR AVIF, Ultra HDR JPEG and HDR JPEG XL. See [export formats](export-formats.md). LumaGuide processing does not initialize CUDA or load NVIDIA VFX; native HDR presentation still requires a compatible Windows graphics device and HDR display.

## NVIDIA TrueHDR

The existing NVIDIA SDK path is unchanged. Its controls are peak luminance (400–2000 nit), contrast (0–200), saturation (0–200), middle gray (10–100), debanding, input exposure (−3 to +3 EV), and CUDA device index.

## LumaGuide

LumaGuide is the name assigned to the supplied inverse tone mapping algorithm. It mixes luminance and maximum RGB to drive highlight expansion, filters the driver in log space with an edge-aware guided filter, applies a smooth highlight curve, adjusts saturation and soft clips to the target peak. It is deterministic CPU processing, not an AI model.

| Control | Range | Meaning |
| --- | --- | --- |
| Peak luminance | 100–4000 nit | Soft clipping limit, not a guarantee that image highlights reach this value |
| Paper white | 50–500 nit, no higher than peak | SDR reference white before highlight expansion |
| Exposure | −3 to +3 EV | Linear-light exposure before highlight analysis; independent of NVIDIA exposure |
| Highlight start | 0–0.99 | sRGB-encoded knee converted to linear light for the expansion curve |
| Highlight curve | 1–5 | Power of the expansion term; larger values concentrate expansion near white |
| Edge-aware smoothing | 0–1 | Blend between the per-pixel driver and its filtered base |
| Saturation | 0–2 | Overall saturation multiplier; 1 is neutral |
| Highlight saturation | 0–2 | Saturation multiplier blended in with highlight gain |

The supplied Natural, Vivid, Bright and Subtle presets are retained. The reference's `deband` field never participated in its calculations, so it is not exposed as a functioning control. LumaGuide does not use NVIDIA contrast, middle gray, debanding or GPU index. It preserves the reference soft clip: with default settings, uniform SDR white produces about 926 nit for a 1000 nit target.

Processing builds one global low-resolution guided base before converting output strips. This avoids strip seams while keeping RGB working buffers bounded. Large images still need a full-resolution scalar base and temporary resizing buffers; the CPU path performs a conservative RAM/commit preflight (48 bytes per pixel plus reserve). Its memory needs and performance differ from TrueHDR, so the TrueHDR VRAM estimate is hidden in CPU mode.

LumaGuide returns absolute BT.709 luminance in nits, converted to scRGB by dividing by 80. Export metadata records the algorithm, engine and settings so results remain identifiable.
