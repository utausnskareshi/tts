"""話者・ボイスクローンプリセットのモデル。"""

from __future__ import annotations

from pydantic import BaseModel


class Voice(BaseModel):
    """内蔵話者/キャラクター、またはスタイル。"""

    id: str  # エンジン固有の話者/スタイルID
    name: str  # 話者名
    style: str | None = None  # スタイル名(ノーマル/あまあま等)
    language: str | None = None
    is_custom: bool = False  # 自作モデル(MYCOE等)か
    sample_url: str | None = None  # 試聴用サンプルのURL/パス


class ClonePreset(BaseModel):
    """ボイスクローンのプリセット(参照音声+メタ情報)。"""

    id: str
    name: str
    engine_id: str  # どのエンジン用に作成したか
    reference_audio_path: str  # 参照音声ファイルのパス
    transcript: str | None = None  # 参照音声の書き起こし(必要なエンジン用)
    created_at: str  # ISO8601文字列
    consent_ack: bool = False  # 本人/権利者の同意を確認済みか(責任あるAI設計)
