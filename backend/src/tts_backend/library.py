"""出力ライブラリ(SQLite)。

生成された各音声のメタデータ(エンジン・話者・テキスト・全パラメータ・
ファイルパス等)を永続化し、検索・再生成・書き出しに用いる。
"""

from __future__ import annotations

from functools import lru_cache

from sqlmodel import Field, Session, SQLModel, create_engine, select

from .config import Settings, get_settings


class LibraryItem(SQLModel, table=True):
    """生成された1音声のライブラリ項目。"""

    id: str = Field(primary_key=True)
    engine_id: str = Field(index=True)
    text: str
    voice_label: str | None = None  # 話者/スタイル/クローン名の表示用
    # 再生成時に設定を正確に復元するための構造化フィールド。
    voice_id: str | None = None
    voice_design_prompt: str | None = None
    reference_audio_path: str | None = None
    reference_transcript: str | None = None
    language: str | None = None  # エンジン固有の言語コード(再生成で復元するため保存)
    # 再生成で生成設定を正確に復元するための追加フィールド(欠落すると再生成が別音声になる)。
    morph_target_voice_id: str | None = None  # VOICEVOX 2話者モーフィングの相手話者
    morph_rate: float | None = None  # モーフィング率(0..1)
    normalize_lufs: float | None = None  # ラウドネス正規化の目標(未指定なら無効)
    trim_silence: bool | None = None  # 前後の無音トリム
    fade_out_ms: int | None = None  # 末尾フェードアウト(ms)
    params_json: str = "{}"  # 生成パラメータ(再生成用)。JSON文字列。
    audio_path: str
    sample_rate: int
    duration_sec: float = 0.0
    audio_format: str = "wav"
    created_at: str = Field(index=True)  # ISO8601
    favorite: bool = Field(default=False, index=True)
    tags: str = ""  # カンマ区切りタグ


class Library:
    """ライブラリ項目の永続化と検索を担う。"""

    def __init__(self, settings: Settings) -> None:
        # DBファイルの親ディレクトリを確実に作成する。
        settings.data_dir.mkdir(parents=True, exist_ok=True)
        # FastAPIのスレッドプールから利用するため check_same_thread を無効化する。
        # 同一 library.db を Library/VoiceLibrary/Dictionary が別々の engine で開くため、
        # ライタロック競合時の待機を許容する(timeout=30 秒。SQLite の busy_timeout 相当)。
        self._engine = create_engine(
            f"sqlite:///{settings.db_path}",
            connect_args={"check_same_thread": False, "timeout": 30},
        )
        SQLModel.metadata.create_all(self._engine)
        self._migrate()

    def _migrate(self) -> None:
        """既存DBに不足カラムを追加する簡易マイグレーション(SQLite)。

        create_all は既存テーブルを変更しないため、後から追加した列は
        ``ALTER TABLE ... ADD COLUMN`` で補う(列が既にあれば何もしない)。
        いずれも NULL 許容のため DEFAULT は不要(既存行は NULL=None で読める)。型は
        SQLite のカラム affinity を実型に合わせる(float→REAL / bool・int→INTEGER /
        str→VARCHAR)ことで、新規行の値が正しい型で往復する。1列でも物理欠落すると
        list()/get() の全列 SELECT が "no such column" で全面失敗するため、まとめて補完する。
        """
        # 初期スキーマより後から追加した列(列名・型は固定リテラルのみ=注入の懸念なし)。
        added_columns: tuple[tuple[str, str], ...] = (
            ("voice_id", "VARCHAR"),
            ("voice_design_prompt", "VARCHAR"),
            ("reference_audio_path", "VARCHAR"),
            ("reference_transcript", "VARCHAR"),
            ("language", "VARCHAR"),
            ("morph_target_voice_id", "VARCHAR"),
            ("morph_rate", "REAL"),
            ("normalize_lufs", "REAL"),
            ("trim_silence", "INTEGER"),
            ("fade_out_ms", "INTEGER"),
        )
        table = LibraryItem.__tablename__
        with self._engine.begin() as conn:
            existing = {
                row[1] for row in conn.exec_driver_sql(f"PRAGMA table_info({table})")
            }
            for column, col_type in added_columns:
                if column not in existing:
                    conn.exec_driver_sql(
                        f"ALTER TABLE {table} ADD COLUMN {column} {col_type}"
                    )

    def add(self, item: LibraryItem) -> LibraryItem:
        """項目を追加する。"""
        with Session(self._engine) as session:
            session.add(item)
            session.commit()
            session.refresh(item)
            return item

    def list(
        self,
        engine_id: str | None = None,
        query: str | None = None,
        favorite: bool | None = None,
    ) -> list[LibraryItem]:
        """条件で絞り込んで項目一覧を返す(新しい順)。"""
        with Session(self._engine) as session:
            stmt = select(LibraryItem)
            if engine_id is not None:
                stmt = stmt.where(LibraryItem.engine_id == engine_id)
            if favorite is not None:
                stmt = stmt.where(LibraryItem.favorite == favorite)
            if query:
                # autoescape=True で LIKE 特殊文字(% / _ / \)をリテラル検索する。未指定だと query 中の
                # % / _ がワイルドカードとして解釈され、検索が黙って誤マッチする(例: '%' で全件ヒット)。
                stmt = stmt.where(LibraryItem.text.contains(query, autoescape=True))  # type: ignore[attr-defined]
            stmt = stmt.order_by(LibraryItem.created_at.desc())  # type: ignore[attr-defined]
            return list(session.exec(stmt).all())

    def get(self, item_id: str) -> LibraryItem | None:
        """IDで1項目を取得する。"""
        with Session(self._engine) as session:
            return session.get(LibraryItem, item_id)

    def delete(self, item_id: str) -> bool:
        """項目を削除する。削除できたら True。"""
        with Session(self._engine) as session:
            item = session.get(LibraryItem, item_id)
            if item is None:
                return False
            session.delete(item)
            session.commit()
            return True

    def update(
        self,
        item_id: str,
        favorite: bool | None = None,
        tags: str | None = None,
    ) -> LibraryItem | None:
        """お気に入り/タグを更新する。"""
        with Session(self._engine) as session:
            item = session.get(LibraryItem, item_id)
            if item is None:
                return None
            if favorite is not None:
                item.favorite = favorite
            if tags is not None:
                item.tags = tags
            session.add(item)
            session.commit()
            session.refresh(item)
            return item


@lru_cache
def get_library() -> Library:
    """ライブラリのシングルトンを返す。"""
    return Library(get_settings())
