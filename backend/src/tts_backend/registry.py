"""エンジンレジストリ。

``manifests/*.json`` を読み込み、各エンジンの ``EngineManifest`` を一元管理する。
具体アダプタの実装は ``register_adapter`` で登録し、必要時に遅延生成する。
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from importlib import resources

from pydantic import ValidationError

from .adapters.base import EngineAdapter
from .domain.engine import EngineInfo
from .domain.install import EngineManifest, InstallSpec

# マニフェスト読み込みの異常(重複・破損)を通知するためのロガー。
logger = logging.getLogger(__name__)

# アダプタ生成関数の型: (EngineInfo, InstallSpec) -> EngineAdapter
AdapterFactory = Callable[[EngineInfo, InstallSpec], EngineAdapter]

# 画面表示の並び順。サイドバー・ダウンロード管理など全画面でこの順序に統一する
# (list_infos が単一の真実源。manifests のファイル名順=アルファベット順に依存しない)。
# 掲載外のエンジンは末尾に回す(将来追加時の安全側)。
_DISPLAY_ORDER = ["irodori", "voicevox", "voxcpm2", "zonos2"]


class EngineRegistry:
    """エンジンのマニフェストとアダプタを管理する。"""

    def __init__(self) -> None:
        self._manifests: dict[str, EngineManifest] = {}
        self._factories: dict[str, AdapterFactory] = {}
        self._adapters: dict[str, EngineAdapter] = {}

    def load_manifests(self) -> None:
        """パッケージ同梱の ``manifests/*.json`` をすべて読み込む。"""
        manifest_dir = resources.files("tts_backend.manifests")
        for entry in manifest_dir.iterdir():
            if not entry.name.endswith(".json"):
                continue
            # 1ファイルでも JSON 破損やスキーマ不一致があると起動全体が失敗するため、
            # どのファイルが原因かを entry.name 付きで明示して再送出する
            # (元の JSONDecodeError / ValidationError では発生源ファイルが分からない)。
            try:
                data = json.loads(entry.read_text(encoding="utf-8"))
                manifest = EngineManifest.model_validate(data)
            except (json.JSONDecodeError, ValidationError) as exc:
                raise RuntimeError(
                    f"マニフェストの読み込みに失敗しました: {entry.name}"
                ) from exc
            # 同一 info.id のマニフェストはサイレント上書き(後勝ち)を避けるため、
            # 格納前に重複を検出して警告する(配布物の二重同梱などの早期発見)。
            if manifest.info.id in self._manifests:
                logger.warning(
                    "重複したエンジンID '%s' を検出しました (%s)。後から読み込んだ定義で上書きします。",
                    manifest.info.id,
                    entry.name,
                )
            self._manifests[manifest.info.id] = manifest

    def register_adapter(self, engine_id: str, factory: AdapterFactory) -> None:
        """エンジンIDに対する具体アダプタの生成関数を登録する。"""
        self._factories[engine_id] = factory

    def list_infos(self) -> list[EngineInfo]:
        """全エンジンの静的記述子を返す(UI表示用、_DISPLAY_ORDER の順に整列)。"""
        order = {eid: i for i, eid in enumerate(_DISPLAY_ORDER)}
        infos = [m.info for m in self._manifests.values()]
        return sorted(infos, key=lambda info: order.get(info.id, len(order)))

    def loaded_adapters(self) -> list[EngineAdapter]:
        """既に生成済みのアダプタのみを返す(終了時の後始末用)。

        get_adapter は未生成なら新規生成するため、終了処理ではこちらを使う。
        """
        return list(self._adapters.values())

    def get_manifest(self, engine_id: str) -> EngineManifest:
        """指定エンジンのマニフェストを返す。"""
        if engine_id not in self._manifests:
            raise KeyError(f"未知のエンジンID: {engine_id}")
        return self._manifests[engine_id]

    def get_adapter(self, engine_id: str) -> EngineAdapter:
        """エンジンの具体アダプタを取得する(生成済みならキャッシュを返す)。"""
        if engine_id in self._adapters:
            return self._adapters[engine_id]
        manifest = self.get_manifest(engine_id)
        factory = self._factories.get(engine_id)
        if factory is None:
            raise NotImplementedError(
                f"エンジン '{engine_id}' のアダプタは未実装です。"
            )
        adapter = factory(manifest.info, manifest.install)
        self._adapters[engine_id] = adapter
        return adapter


# プロセス内シングルトン。
registry = EngineRegistry()
