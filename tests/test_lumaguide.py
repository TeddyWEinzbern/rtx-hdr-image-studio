import json
import os
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import imagecodecs
import numpy as np
import pytest
from PIL import Image
from PySide6.QtWidgets import QApplication

from rtx_hdr_studio.color import srgb8_to_linear
from rtx_hdr_studio.engine import LumaGuideEngine
from rtx_hdr_studio.lumaguide import expand
from rtx_hdr_studio.pipeline import process_files
from rtx_hdr_studio.settings import HdrSettings, LumaGuideSettings
from rtx_hdr_studio.ui.window import StudioWindow


@pytest.mark.parametrize("shape", [(1, 1), (1, 513), (513, 1), (267, 487)])
@pytest.mark.parametrize("smoothing", [0, 0.65, 1])
def test_strips_match_whole_image_and_stay_bounded(shape, smoothing):
    rgb = np.random.default_rng(7).integers(0, 256, (*shape, 3), dtype=np.uint8)
    settings = HdrSettings(
        algorithm="lumaguide",
        local=LumaGuideSettings(smoothing=smoothing, exposure=0.75, saturation=1.2),
    )
    result = LumaGuideEngine().convert(rgb, settings, lambda _: None)
    expected = expand(srgb8_to_linear(rgb), settings.local) / 80
    np.testing.assert_allclose(result, expected, rtol=2e-6, atol=1e-6)
    assert np.isfinite(result).all() and result.min() >= 0
    assert result.max() <= settings.local.peak_nits / 80 + 1e-5


def test_black_and_neutral_white_absolute_luminance():
    p = LumaGuideSettings(smoothing=0, highlight_saturation=1)
    rgb = np.array([[[0, 0, 0], [1, 1, 1]]], np.float32)
    result = expand(rgb, p)
    np.testing.assert_array_equal(result[0, 0], 0)
    # At SDR white the expansion reaches the target before the reference soft clip.
    expected = p.peak_nits * (0.8 + 0.2 * (1 - np.exp(-1)))
    np.testing.assert_allclose(result[0, 1], expected, rtol=1e-6)


@pytest.mark.parametrize(
    "invalid",
    [
        {"paper_white": 0},
        {"peak_nits": float("nan")},
        {"curve": 0},
        {"smoothing": 2},
        {"saturation": True},
        {"peak_nits": 100, "paper_white": 203},
        {"deband": 0.6},
    ],
)
def test_invalid_local_settings(invalid):
    with pytest.raises(ValueError):
        HdrSettings.from_dict({"algorithm": "lumaguide", "local": invalid})


def test_real_cpu_export_without_gpu_setup(tmp_path, monkeypatch):
    from rtx_hdr_studio import engine

    monkeypatch.setattr(engine, "configure_gpu", lambda: pytest.fail("CPU must not load CUDA"))
    path = tmp_path / "gradient.png"
    rgb = np.repeat(np.arange(256, dtype=np.uint8)[None, :, None], 3, axis=2)
    Image.fromarray(rgb).save(path)
    settings = HdrSettings(algorithm="lumaguide")
    results = process_files(
        {
            "settings": settings.to_dict(),
            "mode": "export",
            "files": [str(path)],
            "job_dir": str(tmp_path / "job"),
            "output_dir": str(tmp_path / "out"),
        },
        lambda _: None,
    )
    assert results[0]["algorithm"] == "lumaguide" and "error" not in results[0]
    decoded = imagecodecs.jpegxr_decode(Path(results[0]["output"]).read_bytes())
    expected = LumaGuideEngine().convert(rgb, settings, lambda _: None).astype(np.float16)
    np.testing.assert_array_equal(decoded[..., :3], expected)
    assert decoded[..., :3].max() > 1


def test_real_worker_selects_lumaguide(tmp_path):
    source = tmp_path / "white.png"
    Image.new("RGB", (11, 7), "white").save(source)
    request = tmp_path / "request.json"
    request.write_text(
        json.dumps(
            {
                "settings": HdrSettings(algorithm="lumaguide").to_dict(),
                "mode": "preview",
                "files": [str(source)],
                "job_dir": str(tmp_path / "job"),
                "output_dir": str(tmp_path / "out"),
            }
        )
    )
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}
    result = subprocess.run(
        [sys.executable, "-m", "rtx_hdr_studio.worker", str(request)],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert '"event": "file_error"' not in result.stdout
    assert '"engine": "LumaGuide (CPU)"' in result.stdout
    assert np.load(tmp_path / "job" / "0-hdr.npy")[..., :3].max() > 1


def test_ui_switch_preserves_independent_parameters_and_presets():
    app = QApplication.instance() or QApplication([])
    window = StudioWindow()
    try:
        window.parameters["saturation"].set_value(175)
        window.parameters["exposure"].set_value(-1)
        window.algorithm.setCurrentIndex(1)
        assert window.parameters["saturation"].isHidden()
        assert not window.local_parameters["saturation"].isHidden()
        assert window.device.isHidden() and window.memory_estimate.isHidden()
        window.local_parameters["exposure"].set_value(0.5)
        window.preset.setCurrentText("Vivid")
        assert window.current_settings().local.saturation == 1.08
        window.algorithm.setCurrentIndex(0)
        assert window.current_settings().saturation == 175
        assert window.current_settings().exposure == -1
        window.algorithm.setCurrentIndex(1)
        saved = window.current_settings().to_dict()
        window.apply_settings(HdrSettings.from_dict(saved))
        assert window.current_settings().to_dict() == saved
        window.local_parameters["peak_nits"].set_value(100)
        assert window.current_settings().local.paper_white == 100
        window.apply_settings(replace(HdrSettings(), algorithm="lumaguide"))
        assert window.current_settings().local.paper_white == 203
    finally:
        window.close()
        app.processEvents()
