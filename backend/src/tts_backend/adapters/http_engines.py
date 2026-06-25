"""VOICEVOX 用アダプタ(ローカルHTTPサーバに接続する方式)。

VOICEVOX ENGINE は本アプリが自動ダウンロード・起動・停止を管理する単体エンジンで
(voicevox_setup を参照)、本アダプタはそのローカルHTTP API(:50021)に接続して音声合成を行う。
起動していない/通信に失敗した場合は ``EngineError`` として分かりやすいメッセージで通知する
(API層で400として返す)。
"""

from __future__ import annotations

from typing import Any

import httpx

from ..coercion import coerce_bool
from ..domain.engine import EngineInfo, EngineStatus, InstallState, RunState
from ..domain.install import HttpInstallSpec, InstallSpec
from ..domain.synthesis import SynthesisRequest
from ..domain.voice import Voice
from ..errors import EngineError
from .base import EngineAdapter, ProgressCallback


class HttpTtsAdapter(EngineAdapter):
    """VOICEVOX系HTTPエンジンの共通基底(接続方式)。"""

    def __init__(self, info: EngineInfo, install: InstallSpec) -> None:
        super().__init__(info)
        if not isinstance(install, HttpInstallSpec):
            raise TypeError("HttpTtsAdapter には HttpInstallSpec が必要です。")
        self._spec: HttpInstallSpec = install
        self._base_url = f"http://{install.host}:{install.port}"

    def _client(self, read_timeout: float = 60.0) -> httpx.AsyncClient:
        """エンジン用 HTTP クライアント。

        ``read_timeout`` は応答待ち時間。合成は長文や高サンプルレートで時間がかかる
        ことがあるため、合成時のみ長めに指定する(状態確認・話者取得は既定60s)。
        接続タイムアウト(connect=3.0)は短く保ち、未起動エンジンを素早く検出する。
        """
        return httpx.AsyncClient(
            base_url=self._base_url,
            timeout=httpx.Timeout(read_timeout, connect=3.0),
        )

    def _comm_error(self, exc: httpx.HTTPError) -> EngineError:
        """httpx の通信エラーを、UI向けの ``EngineError`` に変換する。"""
        # 長すぎるテキストは、リクエスト長(URL/リクエストライン/ヘッダ)の上限に当たり 413/414/431 で
        # 失敗しうる(VOICEVOX は text をクエリパラメータ=URL に載せるため、極端な長文で発生する)。
        # 一般の4xx(話者・パラメータ不整合)案内に丸めると原因(長文)を誤誘導するため、専用案内を先に出す。
        if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code in (413, 414, 431):
            return EngineError(
                f"{self.info.name} に渡したテキストが長すぎる可能性があります"
                "(リクエスト長の上限超過)。文章を分割して再試行してください"
                "(長文の朗読は「プロジェクト」画面が便利です)。"
            )
        # 到達済みのアプリ層4xxは未起動扱いせず応答本文を併記する。
        # 4xx(不正な speaker・編集済み audio_query の破損・パラメータ不整合等)は
        # 接続が成功したうえでエンジンがリクエストを拒否したケースであり、
        # 「公式アプリが起動しているか確認してください」に丸めると原因を誤誘導する。
        # モーフィング経路の本文併記(下記 m.text 併記)と対称に、エンジンの実エラー
        # 本文を 500 文字程度に丸めて併記し、原因特定を妨げないようにする。
        if isinstance(exc, httpx.HTTPStatusError) and 400 <= exc.response.status_code < 500:
            detail = exc.response.text.strip()[:500]
            return EngineError(
                f"{self.info.name} がリクエストを拒否しました(話者やクエリ・"
                f"パラメータの不整合の可能性があります)。エンジン応答: {detail}"
            )
        # 合成が時間内に終わらなかった場合は「未起動」ではなく時間切れと案内する
        # (接続自体は成功しているため、未起動扱いはユーザーを誤誘導する)。
        if isinstance(exc, httpx.ReadTimeout):
            return EngineError(
                f"{self.info.name} の音声合成が時間内に完了しませんでした。テキストが長い、"
                "または出力サンプルレートが高い可能性があります。テキストを分割して"
                f"再試行してください。詳細: {exc}"
            )
        return EngineError(
            f"{self.info.name} との通信に失敗しました。公式アプリが起動しているか"
            f"確認してください(ポート {self._spec.port})。詳細: {exc}"
        )

    async def _reachable(self) -> bool:
        """エンジンのHTTP APIに到達できるかを確認する。"""
        try:
            async with self._client() as client:
                resp = await client.get(self._spec.health_path)
                return resp.status_code < 500
        except httpx.HTTPError:
            return False

    async def status(self) -> EngineStatus:
        if await self._reachable():
            return EngineStatus(
                engine_id=self.engine_id,
                install_state=InstallState.INSTALLED,
                run_state=RunState.READY,
                message=None,
            )
        return EngineStatus(
            engine_id=self.engine_id,
            install_state=InstallState.NOT_INSTALLED,
            run_state=RunState.STOPPED,
            message=f"{self.info.name} が起動していません。公式アプリを起動してください。",
        )

    async def install(self, progress: ProgressCallback) -> None:
        # 接続方式のため、起動中エンジンへの到達性を確認するのみ。
        await progress(0.3, f"{self.info.name} への接続を確認中…")
        if not await self._reachable():
            raise EngineError(
                f"{self.info.name} に接続できません。公式アプリ({self.info.homepage})を"
                f"インストールして起動してください(ポート {self._spec.port})。"
            )
        await progress(1.0, f"{self.info.name} に接続できました。")

    async def uninstall(self) -> None:
        # 公式アプリは本アプリの管理外。削除は公式アプリ側で行う。
        raise EngineError(
            f"{self.info.name} は公式アプリのため、本アプリからは削除できません。"
            "公式アプリ側でアンインストールしてください。"
        )

    async def load(self) -> None:
        if not await self._reachable():
            raise EngineError(
                f"{self.info.name} が起動していません。公式アプリを起動してください。"
            )

    async def unload(self) -> None:
        # 外部プロセスのため、本アプリからはアンロードしない。
        return None

    def _float_param(self, request: SynthesisRequest, key: str, default: float) -> float:
        """リクエストのパラメータを float として取り出す(不正値は既定値)。"""
        value = request.params.get(key, default)
        try:
            return float(value)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return default

    @staticmethod
    def _as_bool(value: object, default: bool) -> bool:
        """パラメータを bool として安全に解釈する(共通 ``coerce_bool`` へ委譲)。

        ロジックの実体は ``tts_backend.coercion.coerce_bool`` に一本化している。
        既存の呼び出し箇所(outputStereo / enable_interrogative_upspeak)との
        互換のため、本メソッドは薄いラッパとして残す。
        """
        return coerce_bool(value, default)


class VoicevoxAdapter(HttpTtsAdapter):
    """VOICEVOX エンジン(audio_query + synthesis 方式)。"""

    async def list_voices(self) -> list[Voice]:
        try:
            async with self._client() as client:
                resp = await client.get("/speakers")
                resp.raise_for_status()
                # resp.json() の実体は Any。注釈で list と決め打ちすると非リスト応答(200 の
                # エラーオブジェクト等)で dict のキーを反復し AttributeError になり、_comm_error を
                # 経ずに生例外が漏れる。形状を検証して統一エラー経路へ載せる。
                data: Any = resp.json()
        except httpx.HTTPError as exc:
            raise self._comm_error(exc) from exc
        if not isinstance(data, list):
            raise EngineError(
                f"{self.info.name} から想定外の応答形式が返りました。"
                "公式アプリのバージョンやポート設定を確認してください。"
            )
        voices: list[Voice] = []
        for speaker in data:
            if not isinstance(speaker, dict):
                continue
            name = str(speaker.get("name", ""))
            styles = speaker.get("styles", [])
            if not isinstance(styles, list):
                styles = []
            for style in styles:
                if not isinstance(style, dict):
                    continue
                voices.append(
                    Voice(
                        id=str(style.get("id")),
                        name=name,
                        style=style.get("name"),
                        language="ja",
                    )
                )
        return voices

    async def accent_query(
        self, text: str, voice_id: str, is_kana: bool = False
    ) -> dict[str, Any] | None:
        """アクセント編集用の audio_query を取得する。

        ``is_kana`` 指定時は AquesTalk 風カナ記法を /accent_phrases で解釈し、
        得た accent_phrases を audio_query として組み立てて返す(以降は通常の
        手動編集→/synthesis 経路に流せる)。
        """
        try:
            async with self._client() as client:
                if is_kana:
                    ap = await client.post(
                        "/accent_phrases",
                        params={"text": text, "speaker": voice_id, "is_kana": True},
                    )
                    ap.raise_for_status()
                    return self._wrap_accent_phrases(ap.json(), text)
                resp = await client.post(
                    "/audio_query", params={"text": text, "speaker": voice_id}
                )
                resp.raise_for_status()
                query: dict[str, Any] = resp.json()
        except httpx.HTTPStatusError as exc:
            # 4xx/5xx はエンジンに到達済みのアプリ層エラー(接続失敗ではない)。特に is_kana=true で
            # カナ記法以外(漢字かな交じり等)を渡すと /accent_phrases が 400 を返す。これを
            # 「通信に失敗・公式アプリ未起動」と誤誘導せず、原因に即した明確な案内にする。
            if is_kana and exc.response.status_code == 400:
                raise EngineError(
                    "カナ記法として解釈できませんでした。「カナ記法(AquesTalk)」で取得する場合は、"
                    "カタカナと記号(' / _ 、 等)のみで入力してください。通常の文章(漢字かな交じり)で"
                    "アクセントを取得するときは、カナ記法のチェックを外してください。"
                ) from exc
            raise self._comm_error(exc) from exc
        except httpx.HTTPError as exc:
            raise self._comm_error(exc) from exc
        return query

    @staticmethod
    def _wrap_accent_phrases(accent_phrases: list[Any], kana: str) -> dict[str, Any]:
        """accent_phrases を既定パラメータの audio_query 形に組み立てる。"""
        return {
            "accent_phrases": accent_phrases,
            "speedScale": 1.0,
            "pitchScale": 0.0,
            "intonationScale": 1.0,
            "volumeScale": 1.0,
            "prePhonemeLength": 0.1,
            "postPhonemeLength": 0.1,
            "pauseLengthScale": 1.0,
            "outputSamplingRate": 24000,
            "outputStereo": False,
            "kana": kana,
        }

    async def morphable_targets(self, base_voice_id: str) -> list[str] | None:
        """ベース話者(style id)からモーフィング可能な target style id の一覧を返す。

        VOICEVOX ``/morphable_targets`` は base style id の配列を受け取り、各 base に対して
        ``{target_style_id(str): {is_morphable: bool, ...}}`` を返す。``is_morphable`` が真の
        ものだけを集める。話者ペアの許諾により不可なペアを UI の候補から除外するために使う
        (取得失敗時は None=判定不能としてフロント側はフィルタせず従来どおり全候補を出す)。
        """
        try:
            base = int(base_voice_id)
        except (TypeError, ValueError):
            return None
        try:
            async with self._client() as client:
                resp = await client.post("/morphable_targets", json=[base])
                resp.raise_for_status()
                data: Any = resp.json()
        except httpx.HTTPError:
            # 旧バージョンのエンジンは本エンドポイント非対応(404等)。判定不能として None を返す。
            return None
        if not isinstance(data, list) or not data or not isinstance(data[0], dict):
            return None
        targets: list[str] = []
        for target_id, info in data[0].items():
            if isinstance(info, dict) and info.get("is_morphable"):
                targets.append(str(target_id))
        return targets

    def _apply_params(self, query: dict[str, Any], request: SynthesisRequest) -> None:
        """audio_query に話速・音高等のパラメータを反映する。

        リクエストにパラメータが無いキーは、クエリの既存値を維持する。
        これにより「スライダー設定」と「手動アクセント編集」を両立させる。
        """
        query["speedScale"] = self._float_param(request, "speedScale", float(query.get("speedScale", 1.0)))
        query["pitchScale"] = self._float_param(request, "pitchScale", float(query.get("pitchScale", 0.0)))
        query["intonationScale"] = self._float_param(
            request, "intonationScale", float(query.get("intonationScale", 1.0))
        )
        query["volumeScale"] = self._float_param(request, "volumeScale", float(query.get("volumeScale", 1.0)))
        query["prePhonemeLength"] = self._float_param(
            request, "prePhonemeLength", float(query.get("prePhonemeLength", 0.1))
        )
        query["postPhonemeLength"] = self._float_param(
            request, "postPhonemeLength", float(query.get("postPhonemeLength", 0.1))
        )
        # 句読点等の無音長倍率(新しめの VOICEVOX ENGINE の AudioQuery フィールド。
        # 非対応エンジンでは synthesis 時に無視される)。
        query["pauseLengthScale"] = self._float_param(
            request, "pauseLengthScale", float(query.get("pauseLengthScale", 1.0))
        )
        # ステレオ出力(既定はモノラル)。文字列 "false" 等も正しく解釈する。
        query["outputStereo"] = self._as_bool(
            request.params.get("outputStereo", query.get("outputStereo", False)),
            bool(query.get("outputStereo", False)),
        )
        osr = request.params.get("outputSamplingRate")
        if osr is not None:
            try:
                query["outputSamplingRate"] = int(osr)  # type: ignore[arg-type]
            except (TypeError, ValueError):
                pass

    async def synthesize(self, request: SynthesisRequest) -> bytes:
        if not request.voice_id:
            raise EngineError("話者(voice_id)が指定されていません。")
        speaker = request.voice_id
        try:
            # 合成は長文等で時間がかかるため読み取りタイムアウトを延長する。
            async with self._client(read_timeout=600.0) as client:
                if request.audio_query is not None:
                    # 手動編集済みクエリを優先しつつ、パラメータ(話速等)も反映する。
                    query: dict[str, Any] = dict(request.audio_query)
                else:
                    q = await client.post(
                        "/audio_query", params={"text": request.text, "speaker": speaker}
                    )
                    q.raise_for_status()
                    query = q.json()

                self._apply_params(query, request)
                # 2話者モーフィング: target が指定されていれば /synthesis_morphing を使う。
                if request.morph_target_voice_id:
                    rate = request.morph_rate if request.morph_rate is not None else 0.5
                    rate = max(0.0, min(1.0, float(rate)))
                    m = await client.post(
                        "/synthesis_morphing",
                        params={
                            "base_speaker": speaker,
                            "target_speaker": request.morph_target_voice_id,
                            "morph_rate": rate,
                        },
                        json=query,
                    )
                    if m.status_code == 400:
                        # 400 はモーフィング不可(許諾設定)が最頻だが、不正な speaker・編集済み
                        # audio_query の破損・パラメータ不整合でも返り得る。エンジンの実エラー本文を
                        # 握りつぶさず併記し、原因特定を妨げないようにする(本文は長すぎる場合に丸める)。
                        detail = m.text.strip()[:500]
                        raise EngineError(
                            "モーフィングに失敗しました(話者ペアの許諾設定により同一キャラ内の"
                            "スタイル同士のみ可能な場合があります。編集済みクエリやパラメータの"
                            f"不整合の可能性もあります)。エンジン応答: {detail}"
                        )
                    m.raise_for_status()
                    return m.content
                # 疑問文の語尾上げ(公式既定 true)。UIトグルに対応して明示送出する。
                # 文字列 "false" 等も正しく False と解釈する(bare bool では誤判定するため)。
                upspeak = self._as_bool(
                    request.params.get("enable_interrogative_upspeak", True), True
                )
                s = await client.post(
                    "/synthesis",
                    params={"speaker": speaker, "enable_interrogative_upspeak": upspeak},
                    json=query,
                )
                s.raise_for_status()
                return s.content
        except httpx.HTTPError as exc:
            raise self._comm_error(exc) from exc
