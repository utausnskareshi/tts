"""共通エンジンアダプタのインタフェース。

すべてのTTSエンジンはこの ``EngineAdapter`` を実装する。実行形態(HTTPサーバ/
Pythonワーカー/WSLワーカー)の違いはアダプタ内部に隠蔽し、上位層(API・レジストリ)
からは統一的に扱えるようにする。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from typing import Any

from ..domain.engine import EngineInfo, EngineStatus
from ..domain.synthesis import SynthesisRequest
from ..domain.voice import ClonePreset, Voice

# インストール等の進捗を上位へ通知するコールバック型。
# 引数は (完了割合 0.0-1.0, メッセージ)。
ProgressCallback = Callable[[float, str], Awaitable[None]]


class EngineAdapter(ABC):
    """単一TTSエンジンを制御する抽象基底クラス。"""

    def __init__(self, info: EngineInfo) -> None:
        # マニフェスト由来の静的記述子。
        self.info = info

    @property
    def engine_id(self) -> str:
        """エンジンの一意ID。"""
        return self.info.id

    @abstractmethod
    async def status(self) -> EngineStatus:
        """現在のインストール/実行状態を返す。"""

    @abstractmethod
    async def install(self, progress: ProgressCallback) -> None:
        """環境構築とモデルダウンロードを行う。進捗はコールバックで通知する。"""

    @abstractmethod
    async def uninstall(self) -> None:
        """エンジンの環境・モデルを削除し、ディスクを回収する。"""

    @abstractmethod
    async def load(self) -> None:
        """モデルをメモリ/VRAMにロードし、生成可能状態にする。"""

    @abstractmethod
    async def unload(self) -> None:
        """モデルをアンロードし、VRAM/メモリを解放する。"""

    @abstractmethod
    async def list_voices(self) -> list[Voice]:
        """利用可能な内蔵話者/スタイルの一覧を返す。"""

    @abstractmethod
    async def synthesize(self, request: SynthesisRequest) -> bytes:
        """音声を合成し、WAV形式のバイト列を返す。"""

    async def accent_query(
        self, text: str, voice_id: str, is_kana: bool = False
    ) -> dict[str, Any] | None:
        """アクセント編集用のエンジン固有クエリを返す(対応エンジンのみ)。

        既定では非対応として ``None`` を返す。VOICEVOX等の対応エンジンが
        このメソッドをオーバーライドし、編集可能なクエリ(audio_query)を返す。
        ``is_kana`` が真の場合、text は AquesTalk 風カナ記法として解釈する。
        """
        return None

    async def morphable_targets(self, base_voice_id: str) -> list[str] | None:
        """2話者モーフィングで ``base_voice_id`` からブレンド可能な target voice_id の一覧を返す。

        既定では非対応として ``None`` を返す。VOICEVOX のみオーバーライドし、エンジンの
        ``/morphable_targets`` で許諾されたペアだけを返す(話者ペアの許諾により不可なペアを
        UI のブレンド先候補から除外し、生成時の 400 を未然に防ぐため)。
        """
        return None

    async def create_clone_preset(
        self,
        name: str,
        reference_audio_path: str,
        transcript: str | None,
        consent_ack: bool,
    ) -> ClonePreset:
        """ボイスクローンのプリセットを作成する(対応エンジンのみ)。

        既定では非対応として ``NotImplementedError`` を送出する。
        クローン対応エンジンがこのメソッドをオーバーライドする。
        """
        raise NotImplementedError(
            f"エンジン '{self.engine_id}' はボイスクローンに対応していません。"
        )
