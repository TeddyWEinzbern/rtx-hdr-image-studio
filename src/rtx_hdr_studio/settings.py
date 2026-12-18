"""Validated, immutable processing settings shared by the GUI and worker."""

import math
from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass(frozen=True, slots=True)
class LumaGuideSettings:
    peak_nits: float = 1000.0
    paper_white: float = 203.0
    exposure: float = 0.0
    highlight_start: float = 0.62
    curve: float = 2.4
    smoothing: float = 0.65
    saturation: float = 1.0
    highlight_saturation: float = 1.1

    def __post_init__(self):
        for name, low, high in (
            ("peak_nits", 100, 4000),
            ("paper_white", 50, 500),
            ("exposure", -3, 3),
            ("highlight_start", 0, 0.99),
            ("curve", 1, 5),
            ("smoothing", 0, 1),
            ("saturation", 0, 2),
            ("highlight_saturation", 0, 2),
        ):
            value = getattr(self, name)
            if (
                type(value) not in (int, float)
                or not math.isfinite(value)
                or not low <= value <= high
            ):
                raise ValueError(f"LumaGuide {name} must be finite and between {low} and {high}.")
        if self.paper_white > self.peak_nits:
            raise ValueError("LumaGuide paper white cannot exceed peak luminance.")

    @property
    def ratio(self):
        return self.peak_nits / self.paper_white


@dataclass(frozen=True, slots=True)
class HdrSettings:
    luminance: int = 650
    contrast: int = 100
    saturation: int = 100
    middle_gray: int = 50
    debanding: bool = True
    exposure: float = 0.0
    transfer: str = "srgb"
    background: str = "black"
    device: int = 0
    algorithm: str = "nvidia"
    local: LumaGuideSettings = field(default_factory=LumaGuideSettings)
    export_format: str = "jxr"
    export_json: bool = False

    def __post_init__(self) -> None:
        if type(self.export_json) is not bool:
            raise ValueError("Export JSON must be a boolean.")
        if self.export_format not in ("jxr", "avif", "ultrahdr", "jxl"):
            raise ValueError("Export format must be jxr, avif, ultrahdr or jxl.")
        if self.algorithm not in ("nvidia", "lumaguide"):
            raise ValueError("Algorithm must be nvidia or lumaguide.")
        if not isinstance(self.local, LumaGuideSettings):
            raise ValueError("Local settings must be LumaGuideSettings.")
        for name, low, high in (
            ("luminance", 400, 2000),
            ("contrast", 0, 200),
            ("saturation", 0, 200),
            ("middle_gray", 10, 100),
        ):
            value = getattr(self, name)
            if type(value) is not int or not low <= value <= high:
                raise ValueError(f"{name} must be an integer between {low} and {high}.")
        if (
            type(self.exposure) not in (int, float)
            or not math.isfinite(self.exposure)
            or not -3 <= self.exposure <= 3
        ):
            raise ValueError("Exposure must be finite and between -3 and +3 EV.")
        if self.transfer not in ("srgb", "gamma22"):
            raise ValueError("Input transfer must be srgb or gamma22.")
        if self.background not in ("black", "white"):
            raise ValueError("Background must be black or white.")
        if type(self.debanding) is not bool:
            raise ValueError("Debanding must be a boolean.")
        if type(self.device) is not int or self.device < 0:
            raise ValueError("Device must be a non-negative integer.")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @property
    def preview_peak(self):
        return self.local.peak_nits if self.algorithm == "lumaguide" else self.luminance

    def processing_key(self):
        """Only values affecting the selected algorithm's pixels."""
        shared = (self.algorithm, self.transfer, self.background)
        if self.algorithm == "lumaguide":
            return (*shared, self.local)
        return (
            *shared,
            self.luminance,
            self.contrast,
            self.saturation,
            self.middle_gray,
            self.debanding,
            self.exposure,
            self.device,
        )

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "HdrSettings":
        if not isinstance(data, dict):
            raise ValueError("Settings must be a JSON object.")
        unknown = data.keys() - cls.__dataclass_fields__.keys()
        if unknown:
            raise ValueError(f"Unknown settings: {', '.join(sorted(unknown))}")
        data = data.copy()
        if "local" in data:
            if not isinstance(data["local"], dict):
                raise ValueError("Local settings must be a JSON object.")
            try:
                data["local"] = LumaGuideSettings(**data["local"])
            except TypeError as error:
                raise ValueError(f"Invalid LumaGuide settings: {error}") from error
        return cls(**data)
