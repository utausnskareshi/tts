"""参照音声などのファイルアップロードAPI。"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from pathlib import Path

from fastapi import APIRouter, File, HTTPException, UploadFile
from pydantic import BaseModel

from ..audio import AudioError, get_duration, get_sample_rate, probe_format
from ..config import get_settings
from ..errors import EngineError
from ..library import LibraryItem, get_library
from ..security import validate_reference_path

router = APIRouter(prefix="/uploads", tags=["uploads"])

# 参照音声の上限(メモリ圧迫・巨大POST対策)。
MAX_REFERENCE_BYTES = 50 * 1024 * 1024  # 50MB
# 編集用に取り込む音声の上限(BGM等の長尺も想定し参照音声より大きめ)。
MAX_AUDIO_BYTES = 200 * 1024 * 1024  # 200MB


class UploadResult(BaseModel):
    """アップロード結果(保存先のサーバ側パス)。"""

    path: str


@router.post("/reference", response_model=UploadResult)
async def upload_reference(file: UploadFile = File(...)) -> UploadResult:
    """ボイスクローン用の参照音声を保存し、サーバ側パスを返す。

    1MBずつストリーミング保存し、上限超過時は書きかけを破棄して413を返す。
    """
    settings = get_settings()
    refs_dir = settings.data_dir / "refs"
    refs_dir.mkdir(parents=True, exist_ok=True)
    suffix = Path(file.filename or "ref.wav").suffix or ".wav"
    dest = refs_dir / f"{uuid.uuid4().hex}{suffix}"

    written = 0
    try:
        with dest.open("wb") as out:
            while True:
                chunk = await file.read(1024 * 1024)
                if not chunk:
                    break
                written += len(chunk)
                if written > MAX_REFERENCE_BYTES:
                    raise HTTPException(
                        status_code=413, detail="参照音声が大きすぎます(上限50MB)。"
                    )
                out.write(chunk)
    except Exception:
        # 書き込み中断時(クライアント切断で file.read が送出/ディスクフル等の OSError、
        # サイズ超過の 413 を含む)に、書きかけの部分ファイルが refs/ に残留しないよう除去する。
        # with を抜けた時点で out はクローズ済みのため unlink できる。エラーは握りつぶさず再送出する。
        dest.unlink(missing_ok=True)
        raise
    finally:
        await file.close()
    # 参照音声として復号可能か確認する(取り込み音声 upload_audio と同じプローブ)。
    # 非音声の blob をクローンに使うと合成時に不可解なエラーになるため、アップロード時点で弾く。
    try:
        duration = await get_duration(dest)
        sample_rate = await get_sample_rate(dest) or 0
    except AudioError:
        # ffprobe 不在やプローブのタイムアウト等。保存済みファイルを残さず除去してから通知する
        # (AudioError は EngineError として 400 に正規化される)。
        dest.unlink(missing_ok=True)
        raise
    if duration <= 0 and sample_rate <= 0:
        dest.unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail="参照音声として認識できませんでした。")
    return UploadResult(path=str(dest))


@router.delete("/reference")
async def cleanup_reference(path: str) -> dict[str, bool]:
    """未参照の参照音声ファイルを片付ける(プリセット登録失敗時のロールバック用)。

    フロントは uploadReference 成功後に addVoiceLibrary が失敗した場合、得た path をこのAPIへ
    best-effort で渡す。安全のため refs 配下に限定し、どのプリセット/出力ライブラリ項目からも
    参照されていない場合のみ削除する(共有中ファイルの誤削除を防ぐ)。範囲外/使用中/未存在は
    例外にせず removed=false を返す(呼び出し側は結果を無視してよい)。
    """
    # 出力ライブラリ/プリセットの参照判定は api/voicelib に集約済み。遅延importで循環を避ける。
    from .voicelib import _path_in_use

    try:
        resolved = validate_reference_path(path)
    except EngineError:
        # refs 配下でないパスには触れない(任意ファイル削除の防止)。
        return {"removed": False}
    target = Path(resolved)
    if not target.is_file():
        return {"removed": False}
    # どのプリセット/出力ライブラリ項目からも参照されていないときだけ削除する。
    if _path_in_use(target, exclude_preset_id=""):
        return {"removed": False}
    try:
        target.unlink(missing_ok=True)
    except OSError:
        return {"removed": False}
    return {"removed": True}


@router.post("/audio", response_model=LibraryItem)
async def upload_audio(file: UploadFile = File(...)) -> LibraryItem:
    """編集用に外部音声を取り込み、ライブラリ項目(engine_id=import)として登録する。

    取り込んだ音声は出力ライブラリと同じ仕組み(再生/保存/波形/削除)で扱える。
    """
    settings = get_settings()
    imports_dir = settings.imports_dir
    imports_dir.mkdir(parents=True, exist_ok=True)
    orig_name = file.filename or "audio.wav"
    suffix = Path(orig_name).suffix or ".wav"
    item_id = uuid.uuid4().hex
    dest = imports_dir / f"{item_id}{suffix}"

    written = 0
    try:
        with dest.open("wb") as out:
            while True:
                chunk = await file.read(1024 * 1024)
                if not chunk:
                    break
                written += len(chunk)
                if written > MAX_AUDIO_BYTES:
                    raise HTTPException(
                        status_code=413, detail="音声ファイルが大きすぎます(上限200MB)。"
                    )
                out.write(chunk)
    except Exception:
        # 書き込み中断時(クライアント切断で file.read が送出/ディスクフル等の OSError、
        # サイズ超過の 413 を含む)に、DB 行未作成のまま回収不能な孤児ファイルが imports/ に
        # 残留しないよう除去する。with を抜けた時点で out はクローズ済み。エラーは再送出する。
        dest.unlink(missing_ok=True)
        raise
    finally:
        await file.close()

    try:
        duration = await get_duration(dest)
        sample_rate = await get_sample_rate(dest) or 0
    except AudioError:
        # ffprobe 不在やプローブのタイムアウト等。取り込み途中の孤児ファイルを残さない。
        dest.unlink(missing_ok=True)
        raise
    # 音声として認識できない(尺もSRも取れない)場合は取り込まない。
    if duration <= 0 and sample_rate <= 0:
        dest.unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail="音声ファイルとして認識できませんでした。")

    # 形式はファイル名の拡張子ではなく実コンテナ(ffprobe)で確定する。
    # 中身と拡張子が食い違う取り込み(例: 中身mp3を .wav 名)でも、配信ファイル名・
    # 保存時の既定拡張子が実体と一致するようにする。判定不能時は拡張子にフォールバック。
    try:
        detected = await probe_format(dest)
    except AudioError:
        dest.unlink(missing_ok=True)
        raise
    audio_format = detected or (suffix.lstrip(".").lower() or "wav")
    # 実体に合わせて保存ファイルの拡張子も付け替える(get_duration 等のWAVファストパス誤適用も防ぐ)。
    if detected and dest.suffix.lower() != f".{detected}":
        new_dest = dest.with_name(f"{item_id}.{detected}")
        try:
            dest.rename(new_dest)
            dest = new_dest
        except OSError:
            # リネーム失敗(ロック等)時は実ファイル(dest)の拡張子に合わせ、500・配信名/中身の
            # 不一致・孤児ファイルを避ける(取り込み自体は成立させる)。
            audio_format = dest.suffix.lstrip(".").lower() or audio_format

    item = LibraryItem(
        id=item_id,
        engine_id="import",
        text=orig_name,
        voice_label="取り込み",
        params_json="{}",
        audio_path=str(dest),
        sample_rate=sample_rate,
        duration_sec=duration,
        audio_format=audio_format,
        created_at=datetime.now(timezone.utc).isoformat(),
    )
    # 最終の DB 登録が失敗(DBロック/ディスクフル等)した場合、取り込み済みファイルが imports/ に
    # 追跡不能な孤児として残らないようロールバックする(editor.py の add 失敗処理と同方針)。
    try:
        return get_library().add(item)
    except Exception:
        try:
            get_library().delete(item_id)
        except Exception:  # noqa: BLE001 ロールバックは最善努力
            pass
        dest.unlink(missing_ok=True)
        raise
