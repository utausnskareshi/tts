"""音声合成リクエスト・結果のモデル。"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

from .params import ParamValue


class SynthesisRequest(BaseModel):
    """音声合成のリクエスト。"""

    engine_id: str
    # 巨大入力(数十MB)によるメモリ圧迫の安全網。10万文字は小説1章でも十分余裕で、超過時のみ
    # 422 で弾く(エンジン推奨の max_chars=分割閾値とは別の、エンジン非依存の絶対上限)。
    text: str = Field(max_length=100_000)
    voice_id: str | None = None  # 内蔵話者を使う場合
    clone_preset_id: str | None = None  # クローンプリセットを使う場合
    reference_audio_path: str | None = None  # クローン用の参照音声(サーバ側パス)
    # 参照音声の書き起こし(Ultimate Cloning用)・ボイスデザイン記述。text(100k)と同様、入力境界の
    # 一貫性のため実用上十分な上限を設ける(巨大値での無検証通過を防ぐ。記述は短文想定で小さめ)。
    reference_transcript: str | None = Field(default=None, max_length=10_000)
    voice_design_prompt: str | None = Field(default=None, max_length=2_000)
    language: str | None = None
    # VOICEVOX 2話者モーフィング(指定時、voice_id を base、これを target としてブレンド)。
    morph_target_voice_id: str | None = None
    # 0.0=base寄り 〜 1.0=target寄り。検証を発生源へ集約し、範囲外/NaN/Inf を受理しない
    # (pydantic v2 の ge/le は NaN を比較失敗で弾き Inf も範囲外として拒否する。消費点 http_engines の
    # クランプは多層防御として残す)。
    morph_rate: float | None = Field(default=None, ge=0.0, le=1.0)
    # クローン同意確認。reference_audio_path を指定する場合に必須(UIゲートのサーバ側強制)。
    consent_ack: bool = False
    # ParamSpec.key -> 値 のマップ。型は ParamValue の共用体。
    params: dict[str, ParamValue] = {}
    # 出力・後処理オプション
    # 出力フォーマット(service.synthesize が out_path 拡張子・process_output・LibraryItem.audio_format
    # に使う)。フロント(EnginePage)が送出する。BatchRequest.output_format と同方針。未宣言だと
    # pydantic が黙って破棄し req.output_format が AttributeError になるため、必ず宣言する。
    output_format: Literal["wav", "mp3", "flac"] = "wav"
    # MP3 のビットレート(kbps)。output_format="mp3" のときだけ意味を持つ(CBR -b:a で指定)。
    mp3_bitrate: Literal[192, 320] = 192
    # LUFS ノーマライズ目標値(EBU R128 は負域。pause_after_ms 等と同じく発生源で範囲を強制する)。
    normalize_lufs: float | None = Field(default=None, ge=-70.0, le=0.0)
    trim_silence: bool = False  # 前後の無音をトリムするか
    fade_out_ms: int | None = Field(default=None, ge=0, le=60000)  # 末尾フェードアウト(ミリ秒)
    # VOICEVOX等で、手動編集済みのエンジン固有クエリ(audio_query)を直接指定する場合に使う。
    # 外部APIの不定形JSONを passthrough するため Any を許容する。
    audio_query: dict[str, Any] | None = None


class SynthesisResult(BaseModel):
    """音声合成の結果(出力ライブラリの項目に対応)。"""

    id: str
    engine_id: str
    audio_path: str
    sample_rate: int
    duration_sec: float
    created_at: str  # ISO8601文字列


class SynthesisSegment(BaseModel):
    """バッチ/プロジェクトの1セグメント(小説の段落、または1話者のセリフ)。"""

    engine_id: str
    text: str = Field(max_length=100_000)  # 巨大入力の安全網(SynthesisRequest.text と同方針)
    voice_id: str | None = None
    # 記述/書き起こしの上限は SynthesisRequest と揃える(入力境界の一貫性)。
    voice_design_prompt: str | None = Field(default=None, max_length=2_000)
    reference_audio_path: str | None = None
    reference_transcript: str | None = Field(default=None, max_length=10_000)
    language: str | None = None  # エンジン固有の言語コード(未指定ならエンジン既定)
    consent_ack: bool = False  # 参照音声クローン使用時の同意確認
    params: dict[str, ParamValue] = {}
    speaker_label: str | None = None  # 表示用(話者名/役名)。SRTにも使う。
    # このセグメント後の無音(ms)。0なら既定ギャップ。巨大値での連結バッファ肥大(OOM)を防ぐ上限。
    pause_after_ms: int = Field(default=0, ge=0, le=60000)


class BatchRequest(BaseModel):
    """複数セグメントをまとめて生成・連結するリクエスト。"""

    # 区間数の上限(過大なリクエストでの長時間占有・メモリ肥大を防ぐ安全網。実用上十分な値)。
    segments: list[SynthesisSegment] = Field(max_length=5000)
    # 既定のセグメント間ギャップ(ms)。pause_after_ms と同じく連結バッファ肥大を防ぐ上限を設ける。
    gap_ms: int = Field(default=300, ge=0, le=60000)
    output_format: Literal["wav", "mp3", "flac"] = "wav"
    # MP3 のビットレート(kbps)。output_format="mp3" のときだけ意味を持つ。
    mp3_bitrate: Literal[192, 320] = 192
    normalize_lufs: float | None = Field(default=None, ge=-70.0, le=0.0)
    # 出力ライブラリでの表示名(voice_label に使う任意項目)。長文ナレーション等が、バッチ出力を
    # 「バッチ」ではなく分かりやすい名前で識別できるようにする。未指定なら従来どおり「バッチ」。
    label: str | None = Field(default=None, max_length=100)


class SegmentTiming(BaseModel):
    """連結後の各セグメントの時間情報(SRT生成用)。"""

    index: int
    start_sec: float
    end_sec: float
    text: str
    speaker_label: str | None = None


class BatchResult(BaseModel):
    """バッチ合成の結果(連結音声 + 区間タイミング + SRT)。"""

    id: str
    audio_path: str
    sample_rate: int
    duration_sec: float
    created_at: str
    segments: list[SegmentTiming]
    srt: str


class NarrateSegment(BaseModel):
    """長文ナレーションの1区間(改行で区切られた1行ぶん)とその直後の無音。"""

    text: str = Field(max_length=100_000)  # 巨大入力の安全網(SynthesisSegment と同方針)
    pause_after_ms: int = Field(default=0, ge=0, le=60000)  # この区間後の無音(連結バッファ肥大の上限)


class NarrateRequest(BaseModel):
    """長文を同一話者のまま行単位で生成・連結するリクエスト(話者固定)。

    参照音声クローンで全区間を同一話者にする。クローン対応エンジン(voice_cloning)では、
    ``reference_audio_path`` 未指定かつ ``lock_voice`` のとき、本文冒頭から基準音声を1つ生成して
    全区間のクローン元にする。既存の声を使い回す場合は ``reference_audio_path`` を渡す。
    """

    engine_id: str
    # 区間数の上限(過大なリクエストでの長時間占有・メモリ肥大を防ぐ安全網。BatchRequest と方針を揃える)。
    segments: list[NarrateSegment] = Field(max_length=5000)
    voice_id: str | None = None  # 内蔵話者エンジン(VOICEVOX)用。クローン系では未使用。
    # 基準音声を作るときの声の記述。入力境界の一貫性のため上限を設ける(SynthesisRequest と同方針)。
    voice_design_prompt: str | None = Field(default=None, max_length=2_000)
    language: str | None = None
    # 乱数シード(Irodori/ZONOS2 等)。None/負はサーバが乱数で確定し used_seed で返す(再現用)。
    seed: int | None = None
    lock_voice: bool = True  # 全区間を同一話者にする(参照音声クローン)
    # 保存済みの声(ボイスライブラリのクローンプリセットID)を使う。プリセットは登録時に同意確認済みのため、
    # 実在/合成を問わず本経路でクローンできる(別セッション・別文章での声の使い回しに使う)。
    clone_preset_id: str | None = None
    # 既存の声を再利用する場合の参照音声(サーバ側 refs パス)。ナレーションが生成した声のみ許可。
    # 注: 再利用には lock_voice=True が必須(False だと無視されるため service 層で矛盾入力を弾く)。
    reference_audio_path: str | None = None
    # 参照音声の書き起こし(VoxCPM2 等で使用)。SynthesisRequest と同じ上限。
    reference_transcript: str | None = Field(default=None, max_length=10_000)
    output_format: Literal["wav", "mp3", "flac"] = "wav"
    mp3_bitrate: Literal[192, 320] = 192
    normalize_lufs: float | None = Field(default=None, ge=-70.0, le=0.0)
    label: str | None = Field(default=None, max_length=100)


class NarrateResult(BatchResult):
    """長文ナレーションの結果。連結音声 + 区間/SRT に加え、再現・再利用のための情報を返す。"""

    # 使用したシード(seed 対応エンジンのみ。同一音声の再現に使える)。
    used_seed: int | None = None
    # 全区間で使った基準音声(refs パス)。別の文章で同じ声にするための再利用に使う。
    reference_audio_path: str | None = None
    reference_transcript: str | None = None
