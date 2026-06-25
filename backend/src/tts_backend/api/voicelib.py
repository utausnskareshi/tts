"""ボイスライブラリ(クローンプリセット)のAPIルータ。"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone
from pathlib import Path

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from ..config import get_settings
from ..library import get_library
from ..security import validate_reference_path
from ..voicelib import ClonePresetRow, get_voice_library

router = APIRouter(prefix="/voice-library", tags=["voice-library"])
logger = logging.getLogger("tts_backend")


class PresetInput(BaseModel):
    """クローンプリセットの作成入力。"""

    name: str
    reference_audio_path: str
    transcript: str = ""
    consent_ack: bool = False


@router.get("", response_model=list[ClonePresetRow])
async def list_presets() -> list[ClonePresetRow]:
    """全プリセットを返す。"""
    return get_voice_library().list()


@router.post("", response_model=ClonePresetRow)
async def add_preset(body: PresetInput) -> ClonePresetRow:
    """プリセットを追加する(同意確認を必須とする)。"""
    if not body.consent_ack:
        raise HTTPException(
            status_code=400,
            detail="ボイスクローンには、本人または権利者の同意確認が必要です。",
        )
    # プリセット名は必須(空白のみは弾く)。フロントのゲートに対する信頼境界側の防御。
    name = body.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="プリセット名を入力してください。")
    # 参照音声は refs 配下のみ許可する(任意ファイルパスを拒否)。
    reference = validate_reference_path(body.reference_audio_path)
    # 実在しないパスを指すプリセットの保存を防ぐ(合成時の不可解なエラーを、追加時の明確な400に前倒し)。
    if not Path(reference).is_file():
        raise HTTPException(
            status_code=400,
            detail="参照音声ファイルが見つかりません。先にアップロードしてください。",
        )
    row = ClonePresetRow(
        id=uuid.uuid4().hex,
        name=name,
        reference_audio_path=reference,
        transcript=body.transcript,
        consent_ack=True,
        created_at=datetime.now(timezone.utc).isoformat(),
    )
    return get_voice_library().add(row)


def _path_in_use(audio_path: Path, *, exclude_preset_id: str) -> bool:
    """指定の参照音声ファイルを、他の出力ライブラリ項目または他プリセットが参照しているか。

    パスは保存時に resolve 済みだが、取りこぼし(孤児化)を避けるため両辺を resolve して比較する。
    自分自身(削除対象プリセット)は除外する。単一ユーザのローカルDB前提で全件走査は十分軽量。
    """
    target = audio_path.resolve()

    def same(p: str | None) -> bool:
        if not p:
            return False
        try:
            return Path(p).resolve() == target
        except OSError:
            return False

    if any(same(it.reference_audio_path) for it in get_library().list()):
        return True
    return any(
        preset.id != exclude_preset_id and same(preset.reference_audio_path)
        for preset in get_voice_library().list()
    )


@router.delete("/{preset_id}")
async def delete_preset(preset_id: str) -> dict[str, bool]:
    """プリセットを削除する(参照音声ファイルも片付ける)。"""
    lib = get_voice_library()
    preset = lib.get(preset_id)
    if preset is None:
        raise HTTPException(status_code=404, detail="プリセットが見つかりません。")
    # refs 配下の参照音声のみ削除する(安全のため対象ディレクトリを限定)。
    # 保存パスは add 時に validate_reference_path で resolve 済みのため、判定側も両辺を
    # resolve して字句比較を対称化する(ジャンクション/8.3名/ドライブ大小差での取りこぼし＝孤児化を防ぐ)。
    refs_dir = (get_settings().data_dir / "refs").resolve()
    try:
        audio_path = Path(preset.reference_audio_path).resolve()
        # この参照音声を共有している他の利用者(出力ライブラリ項目・他プリセット)が無い場合のみ
        # 物理削除する。アップロードされた refs ファイルはコピーされず、プリセットと、そのプリセットで
        # 生成した LibraryItem.reference_audio_path が同一ファイルを共有する(uploads.py で uuid 名の単一ファイル)。
        # 共有中に削除すると、出力ライブラリからの再生成(LibraryPage→EnginePage で referencePath を引き継ぐ)が
        # validate は通るのに実ファイル欠落で失敗する宙吊り参照を生むため、参照が残る間は削除しない。
        if refs_dir in audio_path.parents and not _path_in_use(
            audio_path, exclude_preset_id=preset_id
        ):
            audio_path.unlink(missing_ok=True)
    except OSError as exc:
        # ファイル削除の失敗は致命的でない(DB 削除は続行)。握りつぶさず原因をログに残す
        # (出力ライブラリ delete_item と同じ観測性に揃える)。
        logger.warning(
            "参照音声ファイルの削除に失敗しました: %s (%s)", preset.reference_audio_path, exc
        )
    lib.delete(preset_id)
    return {"ok": True}
