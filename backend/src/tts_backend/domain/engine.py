"""エンジンの静的記述子・ケイパビリティ・実行状態のモデル。"""

from __future__ import annotations

from enum import Enum

from pydantic import BaseModel

from .params import ParamSpec


class EngineFeature(str, Enum):
    """エンジンが備える高レベル機能(UIパネルの出し分けに使用)。"""

    VOICE_CLONING = "voice_cloning"  # 参照音声からのボイスクローン
    VOICE_DESIGN = "voice_design"  # テキスト記述から声をゼロから生成
    CROSS_LINGUAL = "cross_lingual"  # 言語をまたいだクローン
    EMOTION_CONTROL = "emotion_control"  # 感情コントロール
    EMOJI_CONTROL = "emoji_control"  # 絵文字マーカーによる表現制御
    ACCENT_EDITING = "accent_editing"  # モーラ単位アクセント/イントネーション編集
    PRESET_VOICES = "preset_voices"  # 内蔵キャラクター/話者
    CUSTOM_MODELS = "custom_models"  # 自作モデル(MYCOE等)
    STREAMING = "streaming"  # ストリーミング(超高速)生成
    MULTI_SPEAKER = "multi_speaker"  # 複数話者
    MORPHING = "morphing"  # 2話者モーフィング(VOICEVOX)
    TRANSCRIPT_CLONING = "transcript_cloning"  # 参照音声の書き起こし併用クローン(VoxCPM2 Hi-Fi)


class EngineRuntime(str, Enum):
    """エンジンの実行形態(統合方式)。"""

    HTTP_SERVER = "http_server"  # ローカルHTTPサーバ(VOICEVOX)
    PY_WORKER = "py_worker"  # 独立uv環境のPythonワーカー(Irodori/VoxCPM2)
    WSL_WORKER = "wsl_worker"  # WSL2上のワーカー(ZONOS2)


class EngineCapabilities(BaseModel):
    """エンジンの能力宣言。フロントエンドのUI生成に利用する。"""

    features: list[EngineFeature] = []
    params: list[ParamSpec] = []
    sample_rate: int = 24000  # 既定の出力サンプルレート(Hz)
    languages: list[str] = []  # 対応言語(表示用)
    max_chars: int | None = None  # 1リクエストの推奨最大文字数(超過時は分割)


class InstallState(str, Enum):
    """インストール状態。"""

    NOT_INSTALLED = "not_installed"
    INSTALLING = "installing"
    INSTALLED = "installed"
    ERROR = "error"


class RunState(str, Enum):
    """実行(ロード)状態。"""

    STOPPED = "stopped"
    LOADING = "loading"
    READY = "ready"
    ERROR = "error"


class EngineInfo(BaseModel):
    """エンジンの静的メタデータ(マニフェスト由来)。"""

    id: str  # 一意ID(例: "voicevox")
    name: str  # 表示名
    runtime: EngineRuntime
    summary: str  # 概要(1行)
    homepage: str | None = None
    license: str | None = None
    requires_gpu: bool = False
    approx_vram_mb: int | None = None  # 推定VRAM使用量(MB)
    heavy: bool = False  # 8GB環境で単一ロード制御の対象とするか
    credit_required: bool = False  # 生成物にクレジット表記が必要か
    capabilities: EngineCapabilities


class EngineStatus(BaseModel):
    """エンジンの実行時状態(動的)。"""

    engine_id: str
    install_state: InstallState
    run_state: RunState
    vram_loaded: bool = False
    message: str | None = None  # エラーメッセージ等
    disk_bytes: int | None = None  # 占有ディスク容量(バイト)
