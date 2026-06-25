"""発音辞書(ユーザー辞書)のAPIルータ。"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from ..dictionary import PronunciationEntry, get_dictionary

router = APIRouter(prefix="/dictionary", tags=["dictionary"])


class EntryInput(BaseModel):
    """辞書エントリの作成入力。"""

    surface: str
    reading: str
    enabled: bool = True


class EntryUpdate(BaseModel):
    """辞書エントリの更新内容。"""

    surface: str | None = None
    reading: str | None = None
    enabled: bool | None = None


@router.get("", response_model=list[PronunciationEntry])
async def list_entries() -> list[PronunciationEntry]:
    """全エントリを返す。"""
    return get_dictionary().list()


def _clean_required(value: str, field_label: str) -> str:
    """前後空白を除去し、空なら 422 を送出する(add/update で共通の入力契約)。

    空白のみの表記は合成テキストの空白を一括置換して全エンジン出力を壊し、空の読みは
    surface→"" の削除マッピングとなり surface を黙って消すため、API 境界で拒否する
    (フロントの trim/必須化に対する多層防御)。
    """
    cleaned = value.strip()
    if not cleaned:
        raise HTTPException(status_code=422, detail=f"{field_label}を入力してください。")
    return cleaned


@router.post("", response_model=PronunciationEntry)
async def add_entry(body: EntryInput) -> PronunciationEntry:
    """エントリを追加する(前後空白を正規化し、空白のみの表記は拒否する)。"""
    surface = _clean_required(body.surface, "表記(surface)")
    reading = _clean_required(body.reading, "読み(reading)")
    entry = PronunciationEntry(
        id=uuid.uuid4().hex,
        surface=surface,
        reading=reading,
        enabled=body.enabled,
        created_at=datetime.now(timezone.utc).isoformat(),
    )
    return get_dictionary().add(entry)


@router.patch("/{entry_id}", response_model=PronunciationEntry)
async def update_entry(entry_id: str, body: EntryUpdate) -> PronunciationEntry:
    """エントリを更新する(部分更新。指定された値のみ add と同じ正規化・空拒否を適用)。"""
    # 部分更新のため None(=未指定)は検証せずスキップし、与えられた値だけ strip+空拒否する。
    # これで add と PATCH の入力契約が一致し、enabled のみの更新は従来どおり通る。
    surface = _clean_required(body.surface, "表記(surface)") if body.surface is not None else None
    reading = _clean_required(body.reading, "読み(reading)") if body.reading is not None else None
    entry = get_dictionary().update(
        entry_id, surface=surface, reading=reading, enabled=body.enabled
    )
    if entry is None:
        raise HTTPException(status_code=404, detail="エントリが見つかりません。")
    return entry


@router.delete("/{entry_id}")
async def delete_entry(entry_id: str) -> dict[str, bool]:
    """エントリを削除する。"""
    if not get_dictionary().delete(entry_id):
        raise HTTPException(status_code=404, detail="エントリが見つかりません。")
    return {"ok": True}
