"""エンジンアダプタ群。

各TTSエンジンの具体アダプタは、共通の ``EngineAdapter`` を実装する。
"""

from __future__ import annotations

from .base import EngineAdapter, ProgressCallback

__all__ = ["EngineAdapter", "ProgressCallback"]
