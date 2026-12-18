import time
from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest
from PIL import Image
from PySide6.QtCore import QObject, Signal
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from rtx_hdr_studio import pipeline
from rtx_hdr_studio.settings import HdrSettings
from rtx_hdr_studio.ui import window as window_module
from rtx_hdr_studio.ui.preview_tasks import load_preview, source_info


class ControlledPreview(QObject):
    event = Signal(dict)
    finished = Signal()
    instances = []

    def __init__(self, request, parent):
        super().__init__(parent)
        self.request = request
        self.log_path = Path(request["job_dir"]) / "worker.log"
        self.outcome = {"cancelled": True}
        self.cancellations = 0
        self.instances.append(self)

    def start(self):
        self.started_at = time.monotonic()

    def cancel(self):
        self.cancellations += 1

    def wait(self, timeout):
        return True

    def result(self):
        directory = self.log_path.parent
        before, after, hdr = (
            directory / "before.png",
            directory / "after.png",
            directory / "hdr.npy",
        )
        Image.new("RGB", (32, 18), "gray").save(before)
        Image.new("RGB", (32, 18), "white").save(after)
        np.save(hdr, np.ones((18, 32, 3), np.float16))
        source = self.request["files"][0]
        stamp = Path(source).stat()
        return {
            "source": source,
            "before": str(before),
            "after": str(after),
            "hdr_preview": str(hdr),
            "output": None,
            "settings": self.request["settings"],
            "statistics": {"peak_luminance_nits": 650},
            "info": {"width": 32, "height": 18, "input_profile": "sRGB"},
            "source_stamp": [stamp.st_mtime_ns, stamp.st_size],
        }

    def complete(self):
        result = self.result()
        self.event.emit(
            {"event": "file_done", "result": result, "job_id": self.request["staging_tag"]}
        )
        self.outcome = {"event": "finished", "results": [result]}
        self.finished.emit()
        return result


@pytest.fixture
def studio(tmp_path, monkeypatch, wait_until):
    app = QApplication.instance() or QApplication([])
    monkeypatch.setenv("RTX_HDR_STUDIO_HOME", str(tmp_path / "data"))
    monkeypatch.setattr(window_module, "JobRunner", ControlledPreview)
    monkeypatch.setattr(window_module.StudioWindow, "_request_gpu", lambda self: None)
    monkeypatch.setattr(window_module.StudioWindow, "_start_decoders", lambda self: None)
    monkeypatch.setattr(
        window_module,
        "load_preview",
        lambda source, result, bg, *_: load_preview(source, result, bg),
    )
    monkeypatch.setattr(window_module, "source_info", lambda source, *_: source_info(source))
    ControlledPreview.instances = []
    path = tmp_path / "image.png"
    Image.new("RGB", (32, 18), "gray").save(path)
    window = window_module.StudioWindow()
    window.show()
    window.add_files([str(path)])
    wait_until(lambda: not window.loading_preview)
    yield window
    window.close()
    app.processEvents()


def test_immediate_cancel_and_only_latest_starts_after_reaping(studio, wait_until):
    assert not studio.live_preview.isChecked()
    studio.live_preview.setChecked(True)
    old = studio.job
    assert len(ControlledPreview.instances) == 1  # No timer or wait required.
    assert studio.parameters["contrast"].isEnabled()
    studio.parameters["contrast"].set_value(110)
    assert old.cancellations >= 1  # Synchronous cancellation on the parameter signal.
    studio.parameters["contrast"].set_value(120)
    studio.parameters["contrast"].set_value(130)
    assert studio.job is old and len(ControlledPreview.instances) == 1
    stale = {"event": "file_done", "result": old.result(), "job_id": old.request["staging_tag"]}
    old.event.emit(stale)
    assert not studio.results  # A late result from a cancelled generation is ignored.
    old.finished.emit()
    assert studio.job is None and studio._live_timer.isActive()
    wait_until(lambda: studio.job is not None)
    assert studio.job is not old and len(ControlledPreview.instances) == 2
    assert studio.job.request["settings"]["contrast"] == 130
    studio.job_event(stale)  # Simulate an already queued event after the old QObject is deleted.
    assert not studio.results


def test_switch_retains_both_algorithms_without_reprocessing(studio, wait_until):
    studio.live_preview.setChecked(True)
    nvidia = studio.job.complete()
    assert studio.job is None
    studio.algorithm.setCurrentIndex(1)
    wait_until(lambda: studio.job is not None)
    local_job = studio.job
    assert local_job.request["settings"]["algorithm"] == "lumaguide"
    assert local_job.request["preview_input"]["path"] == nvidia["before"]
    local = local_job.complete()
    wait_until(lambda: not studio.loading_preview)
    studio.algorithm.setCurrentIndex(0)
    wait_until(lambda: not studio.loading_preview)
    assert (
        studio.results[studio.selected_file()]["hdr_preview"] == nvidia["hdr_preview"]
        and studio.job is None
    )
    studio.algorithm.setCurrentIndex(1)
    wait_until(lambda: not studio.loading_preview)
    assert (
        studio.results[studio.selected_file()]["hdr_preview"] == local["hdr_preview"]
        and studio.job is None
    )
    assert len(ControlledPreview.instances) == 2
    assert Path(nvidia["hdr_preview"]).exists() and Path(local["hdr_preview"]).exists()


def test_off_and_cancel_drop_pending_work(studio):
    studio.live_preview.setChecked(True)
    old = studio.job
    studio.parameters["contrast"].set_value(120)
    studio.live_preview.setChecked(False)
    old.finished.emit()
    assert studio.job is None and not studio._live_pending
    studio.live_preview.setChecked(True)
    old = studio.job
    studio.parameters["contrast"].set_value(130)
    studio.cancel()
    old.finished.emit()
    assert studio.job is None


def test_adding_image_with_live_enabled_keeps_running_controls_busy(studio, tmp_path):
    studio.clear_files()
    studio.live_preview.setChecked(True)
    path = tmp_path / "new.png"
    Image.new("RGB", (32, 18), "white").save(path)
    studio.add_files([str(path)])
    assert studio.job is not None
    assert studio.cancel_button.isVisible()
    assert not studio.export_button.isEnabled() and studio.settings_panel.isEnabled()


def test_preset_restarts_once_and_export_options_do_not(studio, wait_until):
    studio.live_preview.setChecked(True)
    studio.job.complete()
    count = len(ControlledPreview.instances)
    studio.export_format.setCurrentIndex(1)
    studio.export_json.setChecked(True)
    assert studio.job is None
    studio.choose_preset("HDR1000")
    assert studio.job is None
    wait_until(lambda: studio.job is not None)
    assert len(ControlledPreview.instances) == count + 1
    assert studio.job.request["settings"]["luminance"] == 1000


def test_export_blocks_live_restarts(studio):
    studio.start_job("export", studio.files.copy())
    old = studio.job
    assert not studio.settings_panel.isEnabled()
    studio.live_preview.setChecked(True)
    assert studio.job is old and old.cancellations == 0


def test_cache_is_bounded_and_cleanup_preserves_active_algorithm_pair(studio, wait_until):
    studio.live_preview.setChecked(True)
    first = studio.job.complete()
    studio.algorithm.setCurrentIndex(1)
    wait_until(lambda: studio.job is not None)
    second = studio.job.complete()
    for index in range(12):
        result = {**first, "source": f"other-{index}.png"}
        studio._cache_result(result)
    assert len(studio._preview_cache) == 8
    assert (studio.selected_file(), "nvidia") in studio._preview_cache
    assert (studio.selected_file(), "lumaguide") in studio._preview_cache
    studio._purge_job_dirs()
    assert Path(first["before"]).exists() and Path(second["before"]).exists()


def test_stale_source_cache_does_not_skip_regeneration(studio):
    studio.live_preview.setChecked(True)
    studio.job.complete()
    Image.new("RGB", (33, 19), "blue").save(studio.selected_file())
    studio._request_live_preview()
    assert studio.job is not None and "preview_input" not in studio.job.request


def test_repeated_cancel_does_not_accumulate_job_directories(studio):
    studio.live_preview.setChecked(True)
    for value in range(101, 126):
        old = studio.job
        studio.parameters["contrast"].set_value(value)
        assert old.cancellations > 0
        old.finished.emit()
        studio._live_timer.stop()  # Timing is covered separately; stress resource cleanup here.
        studio._start_pending_preview()
    assert len(studio._session_jobs) <= 2
    studio.job.complete()
    assert len(studio._preview_cache) == 1


def test_clear_releases_both_algorithm_caches(studio, wait_until):
    studio.live_preview.setChecked(True)
    studio.job.complete()
    studio.algorithm.setCurrentIndex(1)
    wait_until(lambda: studio.job is not None)
    studio.job.complete()
    wait_until(lambda: not studio.loading_preview)
    studio.clear_files()
    assert not studio._preview_cache and not studio.results
    assert not studio._live_pending and studio.job is None
    assert len(studio._session_jobs) <= 1  # Only the last job log may remain.


def test_reduced_input_is_reused_without_decoding_original_again(tmp_path, monkeypatch):
    source = tmp_path / "source.png"
    Image.new("RGB", (2400, 1200), "white").save(source)
    settings = HdrSettings(algorithm="lumaguide")
    request = {
        "mode": "preview",
        "files": [str(source)],
        "settings": settings.to_dict(),
        "job_dir": str(tmp_path / "first"),
        "output_dir": str(tmp_path / "out"),
    }
    first = pipeline.process_files(request, lambda _: None)[0]
    seen = []
    original = pipeline.load_image

    def record(path, *args, **kwargs):
        seen.append(str(path))
        return original(path, *args, **kwargs)

    monkeypatch.setattr(pipeline, "load_image", record)
    second = pipeline.process_files(
        {
            **request,
            "job_dir": str(tmp_path / "second"),
            "preview_input": {
                "source": str(source),
                "source_stamp": first["source_stamp"],
                "background": "black",
                "path": first["before"],
            },
        },
        lambda _: None,
    )[0]
    assert seen == [first["before"]]
    assert second["processing_size"] == [1920, 960]
    assert (second["info"]["width"], second["info"]["height"]) == (2400, 1200)
    np.testing.assert_array_equal(np.load(first["hdr_preview"]), np.load(second["hdr_preview"]))


def test_real_live_cpu_worker_cancel_and_latest_result(tmp_path, monkeypatch, wait_until):
    app = QApplication.instance() or QApplication([])
    monkeypatch.setenv("RTX_HDR_STUDIO_HOME", str(tmp_path / "data"))
    window = window_module.StudioWindow()
    source = tmp_path / "source.png"
    Image.new("RGB", (2400, 1200), "white").save(source)
    try:
        window.apply_settings(HdrSettings(algorithm="lumaguide"))
        window.add_files([str(source)])
        window.live_preview.setChecked(True)
        first = window.job
        wait_until(lambda: first._process is not None, 10000)
        window.local_parameters["exposure"].set_value(-0.5)
        window.local_parameters["exposure"].set_value(-1)
        assert first._cancelled.is_set()
        wait_until(lambda: window.job is None and str(source) in window.results, 20000)
        result = window.results[str(source)]
        assert result["settings"]["local"]["exposure"] == -1
        assert result["processing_size"] == [1920, 960]
        assert np.load(result["hdr_preview"]).shape == (960, 1920, 3)
        assert len(window._preview_cache) == 1
    finally:
        window.close()
        app.processEvents()


def test_inactive_settings_do_not_invalidate_pixels():
    settings = HdrSettings()
    assert (
        settings.processing_key()
        == replace(settings, local=replace(settings.local, curve=3)).processing_key()
    )
    local = replace(settings, algorithm="lumaguide")
    assert local.processing_key() == replace(local, contrast=150, exposure=1).processing_key()


def test_debounce_waits_200ms_after_last_parameter_change(studio, wait_until):
    studio.live_preview.setChecked(True)
    studio.job.complete()
    studio.parameters["contrast"].set_value(110)
    assert studio.job is None
    QTest.qWait(110)
    assert studio.job is None
    last_change = time.monotonic()
    studio.parameters["contrast"].set_value(120)
    QTest.qWait(110)  # Past the first deadline, but before the reset deadline.
    assert studio.job is None
    wait_until(lambda: studio.job is not None)
    assert studio.job.started_at - last_change >= 0.2
    assert studio.job.request["settings"]["contrast"] == 120
    assert len(ControlledPreview.instances) == 2


def test_slow_worker_teardown_preserves_elapsed_debounce(studio, wait_until):
    studio.live_preview.setChecked(True)
    old = studio.job
    studio.parameters["contrast"].set_value(110)
    assert old.cancellations > 0
    wait_until(lambda: not studio._live_timer.isActive())
    assert studio.job is old  # The timer cannot start a second concurrent worker.
    old.finished.emit()
    assert studio.job is not None and studio.job is not old  # No extra 200ms after reaping.


@pytest.mark.parametrize("action", ["off", "cancel", "clear", "close", "manual"])
def test_pending_timer_does_not_launch_after_cancellation(studio, action):
    studio.live_preview.setChecked(True)
    studio.job.complete()
    studio.parameters["contrast"].set_value(110)
    assert studio._live_timer.isActive()
    if action == "off":
        studio.live_preview.setChecked(False)
    elif action == "manual":
        studio.preview()
    elif action == "clear":
        studio.clear_files()
    elif action == "close":
        studio.close()
    else:
        studio.cancel()
    assert not studio._live_timer.isActive()
    count = len(ControlledPreview.instances)
    QTest.qWait(240)
    assert len(ControlledPreview.instances) == count


@pytest.mark.parametrize("mode", ["preview", "export"])
@pytest.mark.parametrize(
    "size,bounded",
    [((2400, 1200), (1920, 960)), ((800, 1600), (540, 1080)), ((200, 100), (200, 100))],
)
def test_preview_inference_is_bounded_but_export_is_original(tmp_path, mode, size, bounded):
    path = tmp_path / "input.png"
    Image.new("RGB", size, "white").save(path)
    seen = []

    class ProbeEngine:
        name = "size probe"

        def check_resources(self, width, height):
            seen.append((width, height))

        def convert(self, rgb, settings, progress):
            seen.append((rgb.shape[1], rgb.shape[0]))
            raise RuntimeError("size captured")

        def close(self):
            pass

    results = pipeline.process_files(
        {
            "mode": mode,
            "settings": HdrSettings().to_dict(),
            "files": [str(path)],
            "job_dir": str(tmp_path / "job"),
            "output_dir": str(tmp_path / "out"),
        },
        lambda _: None,
        lambda _: ProbeEngine(),
    )
    assert "size captured" in results[0]["error"]
    assert seen == [bounded if mode == "preview" else size] * 2
