import json
import struct
from dataclasses import replace

import imagecodecs
import numpy as np
import pytest
from PIL import Image
from PySide6.QtWidgets import QApplication

from rtx_hdr_studio.color import BT2020_TO_709, pq_to_nits
from rtx_hdr_studio.export import FORMATS, check_export_size, write_hdr
from rtx_hdr_studio.pipeline import process_files
from rtx_hdr_studio.settings import HdrSettings
from rtx_hdr_studio.ui.window import StudioWindow


@pytest.mark.parametrize("format", ["avif", "jxl", "ultrahdr"])
def test_hdr_luminance_color_metadata_and_odd_dimensions(tmp_path, format):
    # Neutral 1000 nit must remain HDR; this catches 80/203/10000 scale errors.
    scrgb = np.full((13, 17, 3), 12.5, np.float32)
    target = tmp_path / ("white" + FORMATS[format][1])
    output = write_hdr(target, scrgb, format)
    blob = output.read_bytes()
    if format == "ultrahdr":
        assert imagecodecs.ultrahdr_check(blob)
        base, gain, metadata = imagecodecs.ultrahdr_decode_jpeg(blob)
        assert base.startswith(b"\xff\xd8") and gain.startswith(b"\xff\xd8")
        assert max(metadata["max_content_boost"]) > 1
        assert imagecodecs.jpeg_decode(base).shape[:2] == scrgb.shape[:2]
        decoded = imagecodecs.ultrahdr_decode(blob)
        nits = decoded[..., :3].astype(np.float32) * 203
    else:
        decoded = getattr(imagecodecs, "avif_decode" if format == "avif" else "jpegxl_decode")(blob)
        nits = pq_to_nits(decoded.astype(np.float64) / (4095 if format == "avif" else 65535))
        if format == "avif":
            assert b"nclx" + struct.pack(">HHH", 9, 16, 9) in blob
    assert decoded.shape[:2] == scrgb.shape[:2]
    # JPEG base/gain-map coding can introduce larger local errors at odd edges.
    np.testing.assert_allclose(nits.mean(), 1000, rtol=0.02)
    np.testing.assert_allclose(nits, 1000, rtol=0.08, atol=3)
    duplicate = write_hdr(target, scrgb, format)
    assert duplicate != output and output.read_bytes() == blob
    assert not list(tmp_path.glob(".rtx-hdr-*"))


def test_jxl_preserves_pq_samples_and_wide_gamut_negative_scrgb(tmp_path):
    # A BT.2020 red has negative green/blue scRGB components. Clip after conversion.
    bt2020 = np.zeros((8, 9, 3), np.float64)
    bt2020[..., 0] = 12.5
    scrgb = (bt2020 @ BT2020_TO_709.T).astype(np.float32)
    blob = write_hdr(tmp_path / "red.jxl", scrgb, "jxl").read_bytes()
    decoded = imagecodecs.jpegxl_decode(blob)
    nits = pq_to_nits(decoded.astype(np.float64) / 65535)
    np.testing.assert_allclose(nits[..., 0], 1000, atol=0.1)
    np.testing.assert_allclose(nits[..., 1:], 0, atol=0.01)


@pytest.mark.parametrize("format", ["avif", "jxl", "ultrahdr"])
def test_black_and_highlights_export_finite(tmp_path, format):
    for value in (0, 50):
        output = write_hdr(
            tmp_path / f"{value}{FORMATS[format][1]}",
            np.full((9, 11, 3), value, np.float32),
            format,
        )
        decoder = {
            "avif": imagecodecs.avif_decode,
            "jxl": imagecodecs.jpegxl_decode,
            "ultrahdr": imagecodecs.ultrahdr_decode,
        }[format]
        decoded = decoder(output.read_bytes())
        assert decoded.shape[:2] == (9, 11) and np.isfinite(decoded).all()


def test_ultrahdr_bad_size_rejected_before_processing(tmp_path, monkeypatch):
    from rtx_hdr_studio import pipeline

    path = tmp_path / "tiny.png"
    Image.new("RGB", (7, 9)).save(path)
    monkeypatch.setattr(pipeline, "load_image", lambda *_: pytest.fail("No decode expected"))
    results = process_files(
        {
            "settings": HdrSettings(algorithm="lumaguide", export_format="ultrahdr").to_dict(),
            "mode": "export",
            "files": [str(path)],
            "job_dir": str(tmp_path / "job"),
            "output_dir": str(tmp_path / "out"),
        },
        lambda _: None,
    )
    assert "8..8192" in results[0]["error"]


@pytest.mark.parametrize("format", ["avif", "jxl", "ultrahdr"])
@pytest.mark.parametrize("value", [np.nan, np.inf, -np.inf])
def test_nonfinite_never_published(tmp_path, format, value):
    with pytest.raises(ValueError, match="finite"):
        write_hdr(
            tmp_path / ("bad" + FORMATS[format][1]), np.full((8, 9, 3), value, np.float32), format
        )
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("size", [(1, 9), (9, 7), (8193, 8)])
def test_ultrahdr_limits_are_explicit(size):
    with pytest.raises(ValueError, match="8..8192"):
        check_export_size("ultrahdr", *size)


@pytest.mark.parametrize("format", ["avif", "jxl", "ultrahdr"])
def test_decode_failure_never_published(tmp_path, monkeypatch, format):
    decoder = {"avif": "avif_decode", "jxl": "jpegxl_decode", "ultrahdr": "ultrahdr_decode"}[format]
    monkeypatch.setattr(imagecodecs, decoder, lambda *_a, **_k: np.zeros((1, 1, 3), np.uint8))
    with pytest.raises(RuntimeError, match="verification"):
        write_hdr(tmp_path / "bad", np.ones((8, 9, 3), np.float32), format)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("export_json", [None, False, True])
def test_batch_formats_sidecars_and_settings_roundtrip(tmp_path, export_json):
    source = tmp_path / "white.png"
    Image.new("RGB", (17, 13), "white").save(source)
    for format in FORMATS:
        settings = HdrSettings(
            algorithm="lumaguide", export_format=format, export_json=bool(export_json)
        )
        assert HdrSettings.from_dict(settings.to_dict()) == settings
        settings_data = settings.to_dict()
        if export_json is None:
            del settings_data["export_json"]  # Existing presets/requests default to no sidecar.
        results = process_files(
            {
                "settings": settings_data,
                "mode": "export",
                "files": [str(source)],
                "job_dir": str(tmp_path / ("job-" + format)),
                "output_dir": str(tmp_path / "out"),
            },
            lambda _: None,
        )
        result = results[0]
        assert "error" not in result, result
        from pathlib import Path

        output = Path(result["output"])
        assert output.suffix == FORMATS[format][1]
        metadata = output.with_suffix(
            ".settings.json" if format == "jxr" else output.suffix + ".settings.json"
        )
        if export_json:
            data = json.loads(metadata.read_text())
            assert data["format"] == FORMATS[format][2] and data["export_format"] == format
            assert data["algorithm"] == "lumaguide" and data["version"] == "1.3.0"
        else:
            assert not metadata.exists()
    assert len(list((tmp_path / "out").glob("*.settings.json"))) == (4 if export_json else 0)


def test_format_choice_survives_algorithm_presets_and_reset():
    app = QApplication.instance() or QApplication([])
    window = StudioWindow()
    try:
        assert not window.export_json.isChecked()
        assert not window.current_settings().export_json
        window.export_json.setChecked(True)
        assert window.current_settings().export_json
        for format in FORMATS:
            window.apply_settings(replace(HdrSettings(), export_format=format, export_json=True))
            window.choose_preset("HDR1000")
            assert window.current_settings().export_format == format
            assert window.current_settings().export_json
            window.algorithm.setCurrentIndex(1)
            window.choose_preset("Vivid")
            window.reset_algorithm()
            assert window.current_settings().export_format == format
            assert window.current_settings().export_json
    finally:
        window.close()
        app.processEvents()


def test_old_settings_default_to_jxr():
    assert HdrSettings.from_dict({}).export_format == "jxr"
    assert not HdrSettings.from_dict({}).export_json
    with pytest.raises(ValueError):
        HdrSettings.from_dict({"export_format": "png"})
    for value in (1, "false", None):
        with pytest.raises(ValueError, match="boolean"):
            HdrSettings.from_dict({"export_json": value})
