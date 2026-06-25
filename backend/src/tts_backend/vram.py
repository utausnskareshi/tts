"""GPU VRAM の監視と、8GB環境向けの単一ロード制御。

VRAM が限られる(8GB)ため、GPUを使うエンジンは原則1つだけロードする。
新たなGPUエンジンをロードする際は、既存のGPUエンジンを先にアンロードする。
"""

from __future__ import annotations

from pydantic import BaseModel

from .domain.engine import EngineInfo


class GpuInfo(BaseModel):
    """GPU の VRAM 状況。"""

    name: str
    total_mb: int
    used_mb: int
    free_mb: int


def query_gpu(index: int = 0) -> GpuInfo | None:
    """NVIDIA GPU の情報を返す。NVMLが無い/GPU非搭載なら ``None``。"""
    try:
        import pynvml
    except ImportError:
        return None
    try:
        pynvml.nvmlInit()
    except Exception:
        # 初期化失敗時は shutdown 不要(init/shutdown の対を崩さない)。
        return None
    try:
        handle = pynvml.nvmlDeviceGetHandleByIndex(index)
        mem = pynvml.nvmlDeviceGetMemoryInfo(handle)
        raw_name = pynvml.nvmlDeviceGetName(handle)
        name = raw_name.decode() if isinstance(raw_name, bytes) else str(raw_name)
        return GpuInfo(
            name=name,
            total_mb=int(mem.total) // (1024 * 1024),
            used_mb=int(mem.used) // (1024 * 1024),
            free_mb=int(mem.free) // (1024 * 1024),
        )
    except Exception:
        # NVML呼び出しに失敗した場合は GPU 情報なしとして扱う。
        return None
    finally:
        # init が成功した場合は必ず shutdown を対で呼ぶ(リーク防止)。
        try:
            pynvml.nvmlShutdown()
        except Exception:
            pass


class LoadManager:
    """ロード中のエンジンを追跡し、単一GPUロードを管理する。"""

    def __init__(self) -> None:
        # engine_id -> EngineInfo (ロード済みのもの)
        self._loaded: dict[str, EngineInfo] = {}

    @property
    def loaded_ids(self) -> list[str]:
        """現在ロード済みのエンジンID一覧。"""
        return list(self._loaded.keys())

    def plan_evictions(self, target: EngineInfo) -> list[str]:
        """``target`` をロードするために先にアンロードすべきエンジンID一覧。

        target がGPUを使う場合、既にロード済みの別のGPUエンジンをすべて
        退避対象とする(VRAMを1モデル分に限定する)。GPUを使わないエンジン
        (VOICEVOX等)は退避不要。
        """
        if not target.requires_gpu:
            return []
        return [
            engine_id
            for engine_id, info in self._loaded.items()
            if engine_id != target.id and info.requires_gpu
        ]

    def mark_loaded(self, info: EngineInfo) -> None:
        """エンジンをロード済みとして記録する。"""
        self._loaded[info.id] = info

    def mark_unloaded(self, engine_id: str) -> None:
        """エンジンのロード記録を解除する。"""
        self._loaded.pop(engine_id, None)

    def fits(self, target: EngineInfo, gpu: GpuInfo | None) -> bool:
        """``target`` の推定VRAMがGPU総容量に収まるか。情報不足なら ``True``。"""
        if gpu is None or target.approx_vram_mb is None:
            return True
        return target.approx_vram_mb <= gpu.total_mb


# プロセス内シングルトン。
load_manager = LoadManager()
