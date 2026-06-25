"""ボイスライブラリ。

クローン用の参照音声プリセット(参照音声+書き起こし+同意フラグ)を保存し、
全エンジン横断で再利用できるようにする。
"""

from __future__ import annotations

from functools import lru_cache

from sqlmodel import Field, Session, SQLModel, create_engine, select

from .config import Settings, get_settings


class ClonePresetRow(SQLModel, table=True):
    """ボイスクローンのプリセット(参照音声+メタ情報)。"""

    id: str = Field(primary_key=True)
    name: str
    reference_audio_path: str  # 参照音声のサーバ側パス
    transcript: str = ""  # 参照音声の書き起こし(Ultimate Cloning用)
    consent_ack: bool = Field(default=False)  # 本人/権利者の同意を確認済みか
    created_at: str  # ISO8601


class VoiceLibrary:
    """ボイスクローンプリセットの永続化を担う。"""

    def __init__(self, settings: Settings) -> None:
        settings.data_dir.mkdir(parents=True, exist_ok=True)
        # 同一 library.db を Library/VoiceLibrary/Dictionary が別々の engine で開くため、
        # ライタロック競合時の待機を許容する(timeout=30 秒。SQLite の busy_timeout 相当)。
        self._engine = create_engine(
            f"sqlite:///{settings.db_path}",
            connect_args={"check_same_thread": False, "timeout": 30},
        )
        SQLModel.metadata.create_all(self._engine)

    def list(self) -> list[ClonePresetRow]:
        with Session(self._engine) as session:
            stmt = select(ClonePresetRow).order_by(ClonePresetRow.created_at.desc())  # type: ignore[attr-defined]
            return list(session.exec(stmt).all())

    def add(self, row: ClonePresetRow) -> ClonePresetRow:
        with Session(self._engine) as session:
            session.add(row)
            session.commit()
            session.refresh(row)
            return row

    def get(self, preset_id: str) -> ClonePresetRow | None:
        with Session(self._engine) as session:
            return session.get(ClonePresetRow, preset_id)

    def delete(self, preset_id: str) -> bool:
        with Session(self._engine) as session:
            row = session.get(ClonePresetRow, preset_id)
            if row is None:
                return False
            session.delete(row)
            session.commit()
            return True


@lru_cache
def get_voice_library() -> VoiceLibrary:
    """ボイスライブラリのシングルトンを返す。"""
    return VoiceLibrary(get_settings())
