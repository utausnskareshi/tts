"""ドメインモデルの集約。

上位層は ``from tts_backend.domain import ...`` で各モデルを参照する。
"""

from __future__ import annotations

from .engine import (
    EngineCapabilities,
    EngineFeature,
    EngineInfo,
    EngineRuntime,
    EngineStatus,
    InstallState,
    RunState,
)
from .install import (
    AssetDownload,
    EngineManifest,
    HttpInstallSpec,
    InstallSpec,
    PyWorkerInstallSpec,
    WslWorkerInstallSpec,
)
from .params import EnumOption, ParamGroup, ParamSpec, ParamType, ParamValue
from .synthesis import SynthesisRequest, SynthesisResult
from .voice import ClonePreset, Voice

__all__ = [
    # params
    "ParamValue",
    "ParamType",
    "ParamGroup",
    "EnumOption",
    "ParamSpec",
    # engine
    "EngineFeature",
    "EngineRuntime",
    "EngineCapabilities",
    "InstallState",
    "RunState",
    "EngineInfo",
    "EngineStatus",
    # install / manifest
    "AssetDownload",
    "HttpInstallSpec",
    "PyWorkerInstallSpec",
    "WslWorkerInstallSpec",
    "InstallSpec",
    "EngineManifest",
    # voice
    "Voice",
    "ClonePreset",
    # synthesis
    "SynthesisRequest",
    "SynthesisResult",
]
