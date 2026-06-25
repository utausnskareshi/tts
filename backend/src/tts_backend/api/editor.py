"""音声ファイル編集のAPIルータ。

ライブラリ項目(生成音声/取り込み音声)を素材に ffmpeg で編集し、結果を新しい
ライブラリ項目(engine_id=editor)として登録して返す。
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from ..audio import AudioError, get_duration, get_sample_rate
from ..config import get_settings
from ..editor import _MAX_SOURCES, available_ops, compute_split_segments, edit
from ..library import LibraryItem, get_library

router = APIRouter(prefix="/editor", tags=["editor"])


class EditRequest(BaseModel):
    """編集リクエスト(操作・素材ライブラリID・パラメータ・出力形式)。"""

    op: str
    # 素材数の上限(過剰な ffmpeg 入力/フィルタグラフ膨張を防ぐ)。超過は 422。コア側でも再ガードする。
    source_ids: list[str] = Field(default_factory=list, max_length=_MAX_SOURCES)
    params: dict[str, Any] = {}
    # 不正値は pydantic が 422 で弾く(従来の黙って wav 化するフォールバックを廃止)。
    output_format: Literal["wav", "mp3", "flac"] = "wav"
    mp3_bitrate: Literal[192, 320] = 192  # MP3 出力時のビットレート(kbps)


class SplitRequest(BaseModel):
    """分割リクエスト(対象ライブラリID・分割位置(秒)・出力形式)。"""

    source_id: str
    # 過剰生成防止のため分割点の上限を設ける(超過は 422)。コア側でも再ガードする。
    points: list[float] = Field(default_factory=list, max_length=200)
    output_format: Literal["wav", "mp3", "flac"] = "wav"
    mp3_bitrate: Literal[192, 320] = 192  # MP3 出力時のビットレート(kbps)


@router.get("/ops")
async def list_ops() -> dict[str, list[str]]:
    """対応している編集操作の一覧を返す。"""
    return {"ops": available_ops()}


@router.post("/run", response_model=LibraryItem)
async def run_edit(req: EditRequest) -> LibraryItem:
    """編集を実行し、結果を新しいライブラリ項目として返す。"""
    if req.op not in available_ops():
        raise HTTPException(status_code=400, detail=f"未対応の操作です: {req.op}")

    lib = get_library()
    sources: list[Path] = []
    for sid in req.source_ids:
        item = lib.get(sid)
        if item is None:
            raise HTTPException(status_code=404, detail=f"素材が見つかりません: {sid}")
        src_path = Path(item.audio_path)
        # DB行はあるが実ファイルが欠落(手動削除/移動)している場合は 404 に統一する(/split と整合)。
        if not src_path.exists():
            raise HTTPException(status_code=404, detail="素材の音声ファイルが見つかりません。")
        sources.append(src_path)

    fmt = req.output_format  # pydantic の Literal で検証済み
    settings = get_settings()
    item_id = uuid.uuid4().hex
    out_path = settings.outputs_dir / f"{item_id}.{fmt}"

    try:
        await edit(req.op, sources, req.params, out_path, mp3_bitrate=req.mp3_bitrate)
    except Exception as exc:  # noqa: BLE001 失敗時に書きかけ/孤児出力を残さないため全例外でロールバック
        out_path.unlink(missing_ok=True)
        # AudioError(ffmpeg失敗・不正パラメータ・空出力等)は 400、それ以外
        # (ffprobe欠落・破損WAVのデコード失敗等で edit() 内から漏れる例外)は 500。
        if isinstance(exc, AudioError):
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        raise

    # メタ取得/DB登録で失敗した場合、追跡されない出力ファイルが孤児として残る
    # (library.delete は DB 行が存在する項目のファイルしか削除しない)。明示的にロールバックする。
    try:
        duration = await get_duration(out_path)
        sample_rate = await get_sample_rate(out_path) or 0
        created = datetime.now(timezone.utc).isoformat()
        label = f"編集:{req.op}"
        item = LibraryItem(
            id=item_id,
            engine_id="editor",
            text=label,
            voice_label=label,
            params_json=json.dumps(
                {"op": req.op, "params": req.params, "sources": req.source_ids},
                ensure_ascii=False,
            ),
            audio_path=str(out_path),
            sample_rate=sample_rate,
            duration_sec=duration,
            audio_format=fmt,
            created_at=created,
        )
        return lib.add(item)
    except Exception:
        # add() は commit 後に refresh するため、コミット済み行が残る隙間がある。
        # DB行(あれば)とファイルの両方をロールバックする(/split と整合)。
        try:
            lib.delete(item_id)
        except Exception:  # noqa: BLE001 ロールバックは最善努力
            pass
        out_path.unlink(missing_ok=True)
        raise


@router.post("/split", response_model=list[LibraryItem])
async def run_split(req: SplitRequest) -> list[LibraryItem]:
    """1つの音声を分割位置(秒)で複数のライブラリ項目に分割する。"""
    lib = get_library()
    source_item = lib.get(req.source_id)
    if source_item is None:
        raise HTTPException(status_code=404, detail=f"素材が見つかりません: {req.source_id}")
    source = Path(source_item.audio_path)
    if not source.exists():
        raise HTTPException(status_code=404, detail="素材の音声ファイルが見つかりません。")

    fmt = req.output_format  # pydantic の Literal で検証済み
    settings = get_settings()
    try:
        segments = await compute_split_segments(source, req.points)
    except AudioError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    total = len(segments)
    results: list[LibraryItem] = []
    written: list[tuple[str, Path]] = []  # (item_id, out_path) ロールバック用
    try:
        for index, (start, end) in enumerate(segments):
            item_id = uuid.uuid4().hex
            out_path = settings.outputs_dir / f"{item_id}.{fmt}"
            # 各セグメントは trim 操作で書き出す(空出力ガード等を共通利用)。
            await edit("trim", [source], {"start": start, "end": end}, out_path, mp3_bitrate=req.mp3_bitrate)
            # ファイル書き出し成功時点で追跡する。後続の lib.add が失敗しても
            # ディスク上のファイルを確実にロールバック対象に含めるため、add より前に記録する。
            written.append((item_id, out_path))
            duration = await get_duration(out_path)
            sample_rate = await get_sample_rate(out_path) or 0
            created = datetime.now(timezone.utc).isoformat()
            label = f"分割:{index + 1}/{total}"
            item = LibraryItem(
                id=item_id,
                engine_id="editor",
                text=label,
                voice_label=label,
                params_json=json.dumps(
                    {"op": "split", "index": index, "start": start, "end": end, "source": req.source_id},
                    ensure_ascii=False,
                ),
                audio_path=str(out_path),
                sample_rate=sample_rate,
                duration_sec=duration,
                audio_format=fmt,
                created_at=created,
            )
            results.append(lib.add(item))
    except Exception as exc:  # noqa: BLE001 中途半端な分割結果を残さないため全例外でロールバック
        # 既に書き出し/登録した分を逆順にロールバックする。
        # lib.delete は DB 行のみ削除する実装(行が無ければ無害)のため、ファイルは別途 unlink する。
        for done_id, done_path in reversed(written):
            try:
                lib.delete(done_id)
            except Exception:  # noqa: BLE001 ロールバックは最善努力(失敗しても続行)
                pass
            try:
                done_path.unlink(missing_ok=True)
            except OSError:
                pass
        # AudioError(不正区間/空出力等)は 400、それ以外(DBロック等)は元例外を伝播し 500。
        if isinstance(exc, AudioError):
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        raise
    return results
