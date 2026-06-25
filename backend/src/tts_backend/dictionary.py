"""発音辞書(ユーザー辞書)。

「表記→読み」の置換を全エンジン共通で合成前テキストに適用する。VOICEVOXはかなを
正しく読み、MLエンジン(Irodori/VoxCPM2/ZONOS2)も日本語かなを読めるため、固有名詞・
専門用語の読み間違いを横断的に改善できる。
"""

from __future__ import annotations

import re
from functools import lru_cache

from sqlmodel import Field, Session, SQLModel, create_engine, select

from .config import Settings, get_settings


class PronunciationEntry(SQLModel, table=True):
    """発音辞書の1エントリ。"""

    id: str = Field(primary_key=True)
    surface: str = Field(index=True)  # 表記(置換元。例: 固有名詞・専門用語)
    reading: str  # 読み(かな)
    enabled: bool = Field(default=True, index=True)
    created_at: str  # ISO8601


class Dictionary:
    """発音辞書の永続化と適用を担う。"""

    def __init__(self, settings: Settings) -> None:
        settings.data_dir.mkdir(parents=True, exist_ok=True)
        # 同一 library.db を Library/VoiceLibrary/Dictionary が別々の engine で開くため、
        # ライタロック競合時の待機を許容する(timeout=30 秒。SQLite の busy_timeout 相当)。
        self._engine = create_engine(
            f"sqlite:///{settings.db_path}",
            connect_args={"check_same_thread": False, "timeout": 30},
        )
        SQLModel.metadata.create_all(self._engine)

    def list(self) -> list[PronunciationEntry]:
        with Session(self._engine) as session:
            stmt = select(PronunciationEntry).order_by(PronunciationEntry.surface)  # type: ignore[arg-type]
            return list(session.exec(stmt).all())

    def add(self, entry: PronunciationEntry) -> PronunciationEntry:
        with Session(self._engine) as session:
            session.add(entry)
            session.commit()
            session.refresh(entry)
            return entry

    def delete(self, entry_id: str) -> bool:
        with Session(self._engine) as session:
            entry = session.get(PronunciationEntry, entry_id)
            if entry is None:
                return False
            session.delete(entry)
            session.commit()
            return True

    def update(
        self,
        entry_id: str,
        surface: str | None = None,
        reading: str | None = None,
        enabled: bool | None = None,
    ) -> PronunciationEntry | None:
        with Session(self._engine) as session:
            entry = session.get(PronunciationEntry, entry_id)
            if entry is None:
                return None
            if surface is not None:
                entry.surface = surface
            if reading is not None:
                entry.reading = reading
            if enabled is not None:
                entry.enabled = enabled
            session.add(entry)
            session.commit()
            session.refresh(entry)
            return entry

    def apply(self, text: str) -> str:
        """有効なエントリの表記を読みへ単一パスで置換する。

        長い表記を優先しつつ、置換結果が次の置換に巻き込まれない(カスケードしない)
        よう、正規表現で一括置換する。
        """
        # 空白のみの表記は除外する(re.escape された空白が alternation に入ると、
        # 合成テキスト中の全空白が読みへ一括置換され、全エンジン出力を黙って壊すため)。
        # 空/空白のみの読みも除外する(surface→"" の削除マッピングが re.sub で surface を
        # 合成テキストから黙って消すため)。add_entry は空読みを拒否するが、旧データ・直接PATCH・
        # 手動DB編集経由の取りこぼしを、唯一の適用箇所で確実に無害化する。
        entries = [
            e for e in self.list() if e.enabled and e.surface.strip() and e.reading.strip()
        ]
        if not entries:
            return text
        entries.sort(key=lambda e: len(e.surface), reverse=True)
        mapping = {e.surface: e.reading for e in entries}
        pattern = re.compile("|".join(re.escape(surface) for surface in mapping))
        return pattern.sub(lambda m: mapping[m.group(0)], text)


@lru_cache
def get_dictionary() -> Dictionary:
    """発音辞書のシングルトンを返す。"""
    return Dictionary(get_settings())
