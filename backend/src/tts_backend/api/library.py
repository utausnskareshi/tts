"""出力ライブラリのAPIルータ。"""

from __future__ import annotations

import logging
import shutil
from pathlib import Path

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel

from ..config import get_settings
from ..library import LibraryItem, get_library

router = APIRouter(prefix="/library", tags=["library"])
logger = logging.getLogger("tts_backend")


class LibraryUpdate(BaseModel):
    """ライブラリ項目の更新内容(お気に入り/タグ)。"""

    favorite: bool | None = None
    tags: str | None = None


class SaveRequest(BaseModel):
    """音声をユーザー指定パスへ保存するリクエスト。"""

    # ネイティブの保存ダイアログでユーザーが選んだ保存先(絶対パス)。
    dest_path: str


@router.get("", response_model=list[LibraryItem])
async def list_items(
    engine_id: str | None = None,
    query: str | None = None,
    favorite: bool | None = None,
) -> list[LibraryItem]:
    """条件で絞り込んでライブラリ項目を返す。"""
    return get_library().list(engine_id=engine_id, query=query, favorite=favorite)


@router.get("/{item_id}", response_model=LibraryItem)
async def get_item(item_id: str) -> LibraryItem:
    """1項目を取得する。"""
    item = get_library().get(item_id)
    if item is None:
        raise HTTPException(status_code=404, detail="項目が見つかりません。")
    return item


@router.get("/{item_id}/audio")
async def get_audio(item_id: str) -> FileResponse:
    """項目の音声ファイルを返す(再生/ダウンロード用)。"""
    item = get_library().get(item_id)
    if item is None:
        raise HTTPException(status_code=404, detail="項目が見つかりません。")
    if not Path(item.audio_path).exists():
        raise HTTPException(status_code=404, detail="音声ファイルが見つかりません。")
    return FileResponse(item.audio_path, filename=f"{item_id}.{item.audio_format}")


@router.post("/{item_id}/save")
async def save_item(item_id: str, body: SaveRequest) -> dict[str, bool]:
    """音声ファイルを、ユーザーがネイティブダイアログで選んだ保存先へコピーする。

    保存先(dest_path)は OS の保存ダイアログでユーザーが明示選択した値を受け取る。
    生成済み音声をそのまま複製する(形式変換はしない)。
    """
    item = get_library().get(item_id)
    if item is None:
        raise HTTPException(status_code=404, detail="項目が見つかりません。")
    source = Path(item.audio_path)
    if not source.exists():
        raise HTTPException(status_code=404, detail="音声ファイルが見つかりません。")
    dest = Path(body.dest_path)
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, dest)
    except OSError as exc:
        raise HTTPException(
            status_code=400, detail=f"保存に失敗しました: {exc}"
        ) from exc
    return {"ok": True}


@router.patch("/{item_id}", response_model=LibraryItem)
async def update_item(item_id: str, update: LibraryUpdate) -> LibraryItem:
    """お気に入り/タグを更新する。"""
    item = get_library().update(item_id, favorite=update.favorite, tags=update.tags)
    if item is None:
        raise HTTPException(status_code=404, detail="項目が見つかりません。")
    return item


@router.delete("/{item_id}")
async def delete_item(item_id: str) -> dict[str, bool]:
    """項目を削除する(音声ファイルも outputs/imports 配下に限り片付ける)。

    DB 行だけ消すと音声ファイルが孤児化し恒久的にディスクを圧迫するため、
    生成物(outputs_dir)と取り込み音声(imports_dir)の格納先に限定してファイル本体も削除する。
    """
    lib = get_library()
    item = lib.get(item_id)
    if item is None:
        raise HTTPException(status_code=404, detail="項目が見つかりません。")
    # 任意パス削除を防ぐため、対象を outputs_dir / imports_dir 配下に限定する(全形式 wav/mp3/flac 対応)。
    # 取り込み音声(engine_id=import)は imports_dir に保存されるため、両方を許可しないと孤児化する。
    # 両辺を resolve() して字句比較を対称化し、ジャンクション/8.3名/ドライブ大小差での取りこぼしも防ぐ。
    settings = get_settings()
    allowed_dirs = [settings.outputs_dir.resolve(), settings.imports_dir.resolve()]
    audio_path = Path(item.audio_path)
    try:
        resolved = audio_path.resolve()
        if any(d in resolved.parents for d in allowed_dirs):
            resolved.unlink(missing_ok=True)
    except OSError as exc:
        # ファイル削除の失敗は致命的でない(DB 削除は続行)。原因が分かるようログに残す。
        logger.warning("音声ファイルの削除に失敗しました: %s (%s)", audio_path, exc)
    lib.delete(item_id)
    # 長文ナレーション(声固定)が自動生成した基準音声(refs/narration_*.wav)は、この出力項目が消えても
    # 自動回収されないと refs/ に累積する。DB行削除後に、他の出力項目/プリセットが共有していない場合のみ
    # 片付ける(共有中の参照を消して宙吊りにしない)。対象は refs 配下かつ narration_ 接頭辞の合成基準音声に
    # 限定し、ユーザがアップロードしたクローン参照(ボイスライブラリ管理)には触れない。
    ref = item.reference_audio_path
    if ref:
        try:
            refs_dir = (settings.data_dir / "refs").resolve()
            resolved_ref = Path(ref).resolve()
            if refs_dir in resolved_ref.parents and resolved_ref.name.startswith("narration_"):
                # 共有判定は遅延importで循環を避ける(voicelib は library を間接参照しうるため)。
                from .voicelib import _path_in_use

                if not _path_in_use(resolved_ref, exclude_preset_id=""):
                    resolved_ref.unlink(missing_ok=True)
        except OSError as exc:
            logger.warning("ナレーション基準音声の片付けに失敗しました: %s (%s)", ref, exc)
    return {"ok": True}
