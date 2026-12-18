"""Batch orchestration, injectable engine, and a small JSON worker protocol."""

import json
import logging
import time
from collections.abc import Callable
from pathlib import Path

from . import __version__
from .color import hdr_statistics, sdr_preview
from .engine import HdrEngine, create_engine
from .export import FORMATS, check_export_size, write_hdr
from .image_io import (
    image_info,
    load_image,
    preview_size,
    resize_linear,
    save_hdr_preview,
    save_sdr_preview,
)
from .job_cache import staging_prefix
from .resources import ProcessingLock, ScratchSpace, release_image
from .settings import HdrSettings

EVENT_PREFIX = "@HDRJSON:"


def process_files(
    request: dict,
    emit: Callable[[dict], None],
    engine_factory: Callable[[int], HdrEngine] | None = None,
) -> list[dict]:
    with ProcessingLock():
        return _process_files(request, emit, engine_factory)


def _process_files(request, emit, engine_factory):
    settings = HdrSettings.from_dict(request["settings"])
    mode = request["mode"]
    if mode not in ("preview", "export"):
        raise ValueError("Job mode must be preview or export.")
    files = request["files"]
    if not isinstance(files, list) or not files or not all(isinstance(p, str) for p in files):
        raise ValueError("A job requires a non-empty list of input paths.")
    job_dir = Path(request["job_dir"])
    job_dir.mkdir(parents=True, exist_ok=True)
    output_dir = Path(request["output_dir"])
    staging_tag = request.get("staging_tag")
    staging_prefix(staging_tag)  # Validate before any work starts.
    engine = engine_factory(settings.device) if engine_factory else create_engine(settings)
    try:
        results = _process_all(
            files,
            settings,
            engine,
            emit,
            job_dir,
            mode,
            output_dir,
            staging_tag,
            request.get("preview_input"),
        )
    except BaseException:
        # Keep the original failure; a second error while closing is only logged.
        try:
            engine.close()
        except Exception:
            logging.getLogger(__name__).exception("Closing the engine after a failure failed")
        raise
    engine.close()
    return results


def _process_all(
    files, settings, engine, emit, job_dir, mode, output_dir, staging_tag, preview_input=None
):
    results = []
    for index, source in enumerate(files):
        started = time.perf_counter()

        def stage(message: str) -> None:
            emit(
                {
                    "event": "progress",
                    "index": index,
                    "source": source,
                    "total": len(files),
                    "filename": Path(source).name,
                    "message": message,
                }
            )

        try:
            stage("Reading image")
            with ScratchSpace(job_dir):
                data = _process_image(
                    source,
                    settings,
                    engine,
                    stage,
                    index,
                    job_dir,
                    mode,
                    output_dir,
                    staging_tag,
                    preview_input,
                )
            result = {
                "source": source,
                **data,
                "settings": settings.to_dict(),
                "gpu": engine.name,
                "algorithm": settings.algorithm,
                "engine": engine.name,
                "seconds": round(time.perf_counter() - started, 3),
                "format": FORMATS[settings.export_format][2],
                "export_format": settings.export_format,
                "version": __version__,
            }
            if result["output"] and settings.export_json:
                try:
                    with (
                        Path(result["output"])
                        .with_suffix(
                            ".settings.json"
                            if settings.export_format == "jxr"
                            else Path(result["output"]).suffix + ".settings.json"
                        )
                        .open("x", encoding="utf-8") as file
                    ):
                        json.dump(result, file, indent=2)
                except OSError as error:
                    result["metadata_warning"] = str(error)
            results.append(result)
            emit({"event": "file_done", "result": result})
        except Exception as error:
            if getattr(engine, "failed", False):
                raise RuntimeError(
                    f"GPU processing failed for {Path(source).name}: {error}"
                ) from error
            # Native failures are isolated by the process boundary. Ordinary
            # per-file failures must not discard other successful batch items.
            failed = {"source": source, "error": str(error)}
            results.append(failed)
            emit({"event": "file_error", **failed})
    return results


def _process_image(
    source,
    settings,
    engine,
    stage,
    index,
    job_dir,
    mode,
    output_dir,
    staging_tag=None,
    preview_input=None,
):
    stamp = Path(source).stat()
    source_stamp = [stamp.st_mtime_ns, stamp.st_size]
    info = image_info(source)
    processing_size = (info["width"], info["height"])
    if mode == "preview":
        processing_size = preview_size(*processing_size)
    if mode == "export":
        check_export_size(settings.export_format, info["width"], info["height"])
    if check := getattr(engine, "check_resources", None):
        check(*processing_size)
    if mode == "preview":
        if (
            isinstance(preview_input, dict)
            and preview_input.get("source") == source
            and preview_input.get("source_stamp") == source_stamp
            and preview_input.get("background") == settings.background
        ):
            rgb, _ = load_image(preview_input["path"], preview=True)
        else:
            rgb, info = load_image(source, settings.background, preview=True)
    else:
        rgb, info = load_image(source, settings.background)
    processing_size = (rgb.shape[1], rgb.shape[0])
    before, after, hdr = [
        job_dir / f"{index}-{name}" for name in ("before.png", "after.png", "hdr.npy")
    ]
    stage("Building original preview")
    save_sdr_preview(before, rgb)
    scrgb = engine.convert(rgb, settings, stage)
    release_image(rgb)
    del rgb
    # Engines may collect statistics while producing the image (one pass less).
    statistics = getattr(engine, "last_statistics", None) or hdr_statistics(scrgb)
    stage("Building preview")
    # Tone-map only the bounded HDR preview rather than another full-size image.
    preview = resize_linear(scrgb, *preview_size(*processing_size))
    save_sdr_preview(after, sdr_preview(preview, settings.preview_peak))
    save_hdr_preview(hdr, preview)
    output = None
    if mode == "export":
        stage(f"Saving and verifying {FORMATS[settings.export_format][0]}")
        output = write_hdr(
            output_dir / f"{Path(source).stem}_HDR{FORMATS[settings.export_format][1]}",
            scrgb,
            settings.export_format,
            staging_tag=staging_tag,
            trusted_range=getattr(engine, "output_range_trusted", False),
        )
    return {
        "output": str(output) if output else None,
        "before": str(before),
        "after": str(after),
        "hdr_preview": str(hdr),
        "info": info,
        "statistics": statistics,
        "processing_size": list(processing_size),
        "statistics_scope": "preview" if mode == "preview" else "full-resolution",
        "source_stamp": source_stamp,
    }
