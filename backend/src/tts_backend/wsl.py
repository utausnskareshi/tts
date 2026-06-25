"""WSL2 の前提パッケージ点検ユーティリティ(ZONOS2 用)。

ZONOS2 はクリーンな WSL2(Ubuntu)では uv / git / build-essential / CUDA Toolkit と、
WSL から GPU が見えること(nvidia-smi)が前提となる。インストール失敗を未然に
切り分けられるよう、各前提の有無を点検して構造化レポートを返す。

WSL コマンドの実行(プレフィックス解決・点検)はアダプタ実装とは独立した一回限りの
診断用途のため、本モジュールに自己完結で実装する(状態を持たない)。
"""

from __future__ import annotations

import asyncio
import contextlib
import sys
import time
from pathlib import Path

from pydantic import BaseModel

from .config import get_settings
from .errors import EngineError

# GUI から起動した際にコンソール窓を出さない(Windows のみ)。
_CREATE_NO_WINDOW = 0x0800_0000 if sys.platform == "win32" else 0


class WslPrereqItem(BaseModel):
    """前提チェックの1項目。"""

    key: str
    label: str
    ok: bool
    hint: str | None = None  # 未充足時の対処方法(WSL内で実行するコマンド等)


class WslPrereqReport(BaseModel):
    """WSL 前提チェックの結果一式。"""

    wsl_available: bool
    distro: str | None = None
    checked: bool = False  # WSL が無く点検自体を実施できなかった場合は False
    items: list[WslPrereqItem] = []
    all_ok: bool = False


async def _ok(prefix: list[str]) -> bool:
    """指定プレフィックスで WSL が利用可能か(`<prefix> -- true`)。"""
    try:
        proc = await asyncio.create_subprocess_exec(
            *prefix,
            "--",
            "true",
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
    except (OSError, ValueError):
        # wsl.exe 不在・引数不正など起動自体の失敗は「利用不可」に倒す。
        return False
    # WSL stall 時の無限待ち防止(20秒でタイムアウト)。破損ディストロや VHDX マウント stall で
    # proc.wait() が無限待ちになり、点検/診断全体がハングするのを防ぐ(_run_ok・_capture や
    # adapters/wsl_zonos.py の _ok と同じ防御パターンに揃える)。超過時は kill して不可に倒す。
    try:
        return (await asyncio.wait_for(proc.wait(), 20.0)) == 0
    except asyncio.TimeoutError:
        proc.kill()
        with contextlib.suppress(ProcessLookupError):
            await proc.wait()
        return False


async def _run_ok(prefix: list[str], script: str, timeout: float = 20.0) -> bool:
    """WSL内でスクリプトを実行し、終了コード0なら True。失敗/タイムアウトは False。"""
    try:
        proc = await asyncio.create_subprocess_exec(
            *prefix,
            "--",
            "bash",
            "-lc",
            script,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
    except (OSError, ValueError):
        return False
    try:
        return (await asyncio.wait_for(proc.wait(), timeout)) == 0
    except asyncio.TimeoutError:
        proc.kill()
        with contextlib.suppress(ProcessLookupError):
            await proc.wait()
        return False


# uv は ~/.local/bin に入るため PATH を明示する(login shell でも確実に解決)。
_PATH_PREFIX = 'export PATH="$HOME/.local/bin:$PATH"; '

# 点検項目: (key, ラベル, 判定スクリプト, 未充足時のヒント)。
_CHECKS: list[tuple[str, str, str, str]] = [
    (
        "uv",
        "uv(Pythonパッケージ管理)",
        _PATH_PREFIX + "command -v uv",
        "ZONOS2 を一度インストールすると自動導入されます(またはインストール手順の uv を実行)。",
    ),
    (
        "git",
        "git",
        "command -v git",
        "WSL内で `sudo apt-get update && sudo apt-get install -y git` を実行してください。",
    ),
    (
        "build",
        "build-essential(gcc/g++)",
        "command -v gcc",
        "WSL内で `sudo apt-get update && sudo apt-get install -y build-essential` を実行してください。",
    ),
    (
        "cuda",
        "CUDA Toolkit(nvcc)",
        "command -v nvcc",
        "NVIDIA の手順で WSL 用 CUDA Toolkit(ドライバと整合するバージョン)を導入してください。",
    ),
    (
        "gpu",
        "GPU 認識(nvidia-smi)",
        "nvidia-smi -L",
        "Windows 側の NVIDIA ドライバ(WSL対応)を最新化し、WSL を再起動してください。",
    ),
]


async def _dedicated_prefix(distro: str) -> list[str] | None:
    """アプリ専用ディストロを root で実行するプレフィックス(登録済みなら返す)。

    既定ディストロへのフォールバックは行わない(専用ディストロのみを点検対象とする)。
    """
    prefix = ["wsl", "-d", distro, "-u", "root"]
    return prefix if await _ok(prefix) else None


async def check_prerequisites(distro: str = "TTSVoiceStudio-Zonos2") -> WslPrereqReport:
    """専用WSLディストロ上の ZONOS2 前提パッケージを点検して結果を返す。"""
    prefix = await _dedicated_prefix(distro)
    if prefix is None:
        # 専用ディストロが未作成 = まだ ZONOS2 を導入していない(導入時に自動作成される)。
        return WslPrereqReport(
            wsl_available=await feature_ready(),
            distro=distro,
            checked=False,
            all_ok=False,
            items=[
                WslPrereqItem(
                    key="wsl",
                    label=f"専用WSLディストロ({distro})",
                    ok=False,
                    hint="ダウンロード管理から ZONOS2 を導入すると、専用ディストロが自動作成されます。",
                )
            ],
        )

    used_distro = prefix[2] if len(prefix) >= 3 else "(既定ディストロ)"
    items: list[WslPrereqItem] = [
        WslPrereqItem(key="wsl", label=f"WSL2({used_distro})", ok=True)
    ]
    # 各前提を順に点検する(WSLウォームアップ後は各チェックは短時間で完了する)。
    for key, label, script, hint in _CHECKS:
        ok = await _run_ok(prefix, script)
        items.append(WslPrereqItem(key=key, label=label, ok=ok, hint=None if ok else hint))

    all_ok = all(item.ok for item in items)
    return WslPrereqReport(
        wsl_available=True,
        distro=used_distro,
        checked=True,
        items=items,
        all_ok=all_ok,
    )


# ---- WSL2 機能 / 専用ディストロのライフサイクル ----


# _capture の「実プロセス終了ではない失敗」(起動失敗/タイムアウトで kill)を表す専用センチネル。
# 実際の WSL コマンドが返す非ゼロ終了コードは正の値(典型的に 1)であり、負値は取り得ないため、
# -1 を「コマンドが正常に終了コードを返せなかった」一過性の失敗の目印に使う。これにより呼び出し側は
# 「実非ゼロ終了(真に未導入/未有効)」と「一時的 stall(再プローブすべき)」を区別できる。
# なお -1 も従来どおり falsy ではない/`code != 0`・`code == 0` 判定とは整合する(0 ではない=失敗扱い)ため、
# センチネルを特別扱いしない既存呼び出し箇所(distro_registered 等)は従来どおり「失敗」として扱える。
_CAPTURE_TRANSIENT_FAILURE = -1


async def _capture(args: list[str], timeout: float = 120.0) -> tuple[int, str]:
    """Windows コマンドを実行し、(終了コード, 結合出力) を返す。失敗/タイムアウトも安全に扱う。

    起動失敗・タイムアウト(プロセスを kill)は実際の終了コードが得られないため、実非ゼロ終了と
    区別できるよう ``_CAPTURE_TRANSIENT_FAILURE``(-1)を返す。呼び出し側はこの一過性失敗を
    検出してキャッシュ汚染を避け、次回再プローブできる。
    """
    try:
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            creationflags=_CREATE_NO_WINDOW,
        )
    except (OSError, ValueError) as exc:
        # 起動自体に失敗(実際の終了コードは存在しない)。一過性失敗センチネルで通知する。
        return _CAPTURE_TRANSIENT_FAILURE, str(exc)
    try:
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        with contextlib.suppress(ProcessLookupError):
            await proc.wait()
        # タイムアウトで kill = プロセスが終了コードを返せなかった一過性失敗(実非ゼロ終了とは別物)。
        return _CAPTURE_TRANSIENT_FAILURE, "timeout"
    # wsl.exe は UTF-16LE、powershell 等は UTF-8 で出力する。生バイト中の NUL の有無で
    # 判別する(UTF-16LE は ASCII でも \x00 を含むが、UTF-8 は通常含まない)。
    # デコード後の \x00 有無では ASCII の UTF-8 を取りこぼし文字化けするため、生バイトで判定する。
    # UTF-16LE 先頭の BOM(U+FEFF)も除去する(残ると一覧の名前一致を取りこぼす)。
    raw = stdout or b""
    if b"\x00" in raw:
        text = raw.decode("utf-16-le", errors="ignore").lstrip("﻿")
    else:
        text = raw.decode("utf-8", errors="ignore")
    return proc.returncode or 0, text


# WSL2 機能の有無は1リクエスト中(診断/ウィザード/各 status())に複数箇所から問われるが、
# `wsl --status` は応答の遅い環境で20秒近くかかる。短いTTLで結果を共有し、同一リクエスト内の
# 二重起動(例: get_diagnostics の gather 内 zonos2.status() と末尾 wsl_available)を1回に束ねる。
_FEATURE_READY_CACHE: tuple[float, bool] | None = None
_FEATURE_READY_TTL = 5.0  # 秒。一連の問い合わせを束ねつつ、WSL の後付け有効化も次回診断で反映できる短さ。
_feature_ready_lock = asyncio.Lock()


async def feature_ready() -> bool:
    """WSL2 機能(カーネル/仮想マシンプラットフォーム)が利用可能か(短時間キャッシュ・単一フライト)。

    ``wsl --status`` の終了コードと**出力内容**の両方で判定する。未導入/未有効化では非ゼロ終了に
    なるが、仮想マシンプラットフォーム(VMP)だけ無効の場合は exit 0 のまま出力に「仮想化が無効で
    WSL2 を開始できない」案内が出る(本アプリで WSL2 を無効化した後など)。終了コードだけ見ると
    取りこぼすため、出力の無効化案内も検出する(その場合は管理者での再有効化＋再起動が必要)。
    応答が遅い WSL でも、同一リクエスト内の複数呼び出しが20秒プローブを重複起動しないよう短時間共有する。
    """
    global _FEATURE_READY_CACHE
    cached = _FEATURE_READY_CACHE
    if cached is not None and time.monotonic() - cached[0] < _FEATURE_READY_TTL:
        return cached[1]
    # 同時呼び出しが重複起動しないよう直列化する(先行者の結果を後続が共有する)。
    async with _feature_ready_lock:
        cached = _FEATURE_READY_CACHE
        if cached is not None and time.monotonic() - cached[0] < _FEATURE_READY_TTL:
            return cached[1]
        code, out = await _capture(["wsl", "--status"], timeout=20.0)
        # 一過性失敗(起動失敗/タイムアウトで kill: code==_CAPTURE_TRANSIENT_FAILURE)は、実際には
        # 有効な WSL2 が一時 stall しただけの可能性がある。これを「未導入(ready=False)」として5秒
        # キャッシュすると、stall 直後の最大5秒間 WSL2 が誤って未導入扱いされる。よってこの場合は
        # キャッシュへ書き込まず False を return し、次回呼び出しで再プローブできるようにする。
        if code == _CAPTURE_TRANSIENT_FAILURE:
            return False
        # wsl --status は VMP(仮想マシンプラットフォーム)が無効でも exit 0 を返すが、出力に
        # 「仮想化が有効でないため WSL2 を開始できない」案内(aka.ms/enablevirtualization・
        # 仮想マシン プラットフォーム等)を出す。exit code だけ見ると無効を見抜けず、UI が
        # 「インストール」を表示して wsl --import が HCS_E_SERVICE_NOT_AVAILABLE で失敗する
        # (本アプリで WSL2 を無効化→再有効化前の状態などで発生)。ロケール差に強い言語非依存の
        # aka.ms URL を主判定にし、機能名トークンも併用して無効を検出し『未準備』に倒す。
        lowered = out.lower()
        vmp_disabled = (
            "enablevirtualization" in lowered
            or "virtualmachineplatform" in lowered
            or "virtual machine platform" in lowered
            or "仮想マシン プラットフォーム" in out
        )
        ready = code == 0 and not vmp_disabled
        _FEATURE_READY_CACHE = (time.monotonic(), ready)
        return ready


async def distro_registered(name: str) -> bool:
    """指定名の WSL ディストロが登録済みか(`wsl --list --quiet`)。"""
    code, text = await _capture(["wsl", "--list", "--quiet"], timeout=20.0)
    if code != 0:
        return False
    # 各行の NUL/BOM(U+FEFF)を除去して名前一致を取りこぼさないようにする(多層防御)。
    names = {line.strip().replace("\x00", "").strip("﻿") for line in text.splitlines()}
    return name in names


def _wsl_marker() -> Path:
    """このアプリが WSL2 機能を有効化したことを記録するマーカーのパス。

    data_dir/wsl 配下に置く。これが存在する=「WSL2 はこのアプリが導入した」ことを表し、
    ZONOS2 削除時に WSL2 機能を無効化してよいかの判定に使う(ユーザーが元々持っていた WSL2 や
    他用途(Docker等)の WSL2 を巻き込んで無効化しないための安全弁)。
    """
    return get_settings().wsl_dir / ".app_enabled_wsl2"


def app_enabled_wsl2() -> bool:
    """このアプリが WSL2 機能を有効化したか(マーカーの有無)。"""
    return _wsl_marker().is_file()


def mark_app_enabled_wsl2() -> None:
    """「このアプリが WSL2 を有効化した」ことを記録する(install_feature_elevated 成功時)。"""
    marker = _wsl_marker()
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("1", encoding="utf-8")


def clear_app_enabled_wsl2() -> None:
    """WSL2 有効化マーカーを削除する(無効化を実行した後)。"""
    with contextlib.suppress(OSError):
        _wsl_marker().unlink()


async def install_feature_elevated() -> None:
    """WSL2 機能を有効化する(管理者昇格・要再起動)。既定ディストロは入れない。

    ``wsl --install``(素)は既定 Ubuntu まで入れて初回ユーザー作成(OOBE)のコンソールを
    自動起動してしまい、ユーザーが誤操作しうる。これを避けるため、ディストロを一切入れない
    DISM による機能有効化に切り替える:
      1. VirtualMachinePlatform 機能を有効化
      2. Microsoft-Windows-Subsystem-Linux 機能を有効化
    (以前あった `wsl --update` は再起動前=VMP未活性で wsl.exe を呼び、仮想化未有効の案内ウィンドウ/
     エラーダイアログを出すため除去した。Windows 11 はカーネル同梱のため機能有効化＋再起動で WSL2 が動く。)
    ディストロを作らないため OOBE コンソールは原理的に出ない(ZONOS2 は別途 import する
    専用ディストロを root で使う)。昇格プロセスは非表示・非対話(DISM 進捗のみ)。
    バックエンドは非昇格のため PowerShell の ``Start-Process -Verb RunAs`` で UAC を出す。
    完了後は Windows 再起動が必要。本関数は feature_ready()==False のときのみ呼ばれる。
    """
    # cmd /c で2つの DISM を順次実行する(& は順に実行。DISM の 3010=要再起動は成功扱い)。
    # 以前は末尾に `wsl --update` を付けていたが、これは再起動前(VMP 未活性)に wsl.exe を呼ぶため、
    # 「仮想化が有効でない/WSL2 を開始できない」案内ウィンドウやエラーダイアログが出る原因になる。
    # Windows 11 では WSL 本体(Store/inbox)とカーネルが導入済みのため、機能を有効化して再起動すれば
    # WSL2 は動作する(カーネル導入のための wsl --update は不要)。よってここでは wsl.exe を呼ばない。
    chain = (
        "dism /online /enable-feature /featurename:VirtualMachinePlatform /all /norestart "
        "& dism /online /enable-feature /featurename:Microsoft-Windows-Subsystem-Linux /all /norestart"
    )
    # 昇格した cmd を非表示・完了待ち(-Wait)で起動する。UAC 拒否時は Start-Process が例外を
    # 投げ、外側 powershell が非ゼロ終了する。
    outer = (
        "Start-Process -FilePath cmd.exe -Verb RunAs -WindowStyle Hidden -Wait "
        "-ArgumentList '/c','" + chain + "'"
    )
    code, text = await _capture(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", outer], timeout=600.0
    )
    if code != 0:
        # UAC 拒否やコマンド不在など。意味あるメッセージで通知する。
        raise EngineError(
            "WSL2 の自動セットアップを開始できませんでした"
            "(管理者の許可が必要です)。詳細: " + text.strip()
        )
    # 「このアプリが WSL2 を有効化した」ことを記録する。ZONOS2 削除時に、ユーザーが元々
    # 持っていた WSL2 を巻き込まず、アプリ導入分だけを無効化できるようにするための目印。
    mark_app_enabled_wsl2()


async def disable_feature_elevated() -> None:
    """このアプリが有効化した WSL2 機能を無効化する(管理者昇格・要再起動)。

    ``install_feature_elevated`` と対称に、DISM で Microsoft-Windows-Subsystem-Linux と
    VirtualMachinePlatform を無効化する(/norestart)。完了後は Windows 再起動が必要。
    DISM の 3010(=要再起動)は Start-Process -Wait の外側 powershell の終了コードには伝播
    しない(コード判定は UAC 拒否=Start-Process 例外の検知が目的。install と同方針)。
    **WSL2 のWindows機能本体を無効化するため、他用途(Docker/他ディストロ)があれば影響する。
    呼び出し側で app_enabled_wsl2()=True(アプリが導入した)を確認してから呼ぶこと。**
    """
    chain = (
        "dism /online /disable-feature /featurename:Microsoft-Windows-Subsystem-Linux /norestart "
        "& dism /online /disable-feature /featurename:VirtualMachinePlatform /norestart"
    )
    outer = (
        "Start-Process -FilePath cmd.exe -Verb RunAs -WindowStyle Hidden -Wait "
        "-ArgumentList '/c','" + chain + "'"
    )
    code, text = await _capture(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", outer], timeout=600.0
    )
    if code != 0:
        raise EngineError(
            "WSL2 の無効化を開始できませんでした(管理者の許可が必要です)。詳細: " + text.strip()
        )


async def import_distro(
    name: str, install_dir: str | Path, rootfs_tar: str | Path
) -> None:
    """rootfs から専用 WSL ディストロを作成する(`wsl --import`、管理者不要)。"""
    Path(install_dir).mkdir(parents=True, exist_ok=True)
    code, text = await _capture(
        ["wsl", "--import", name, str(install_dir), str(rootfs_tar)], timeout=600.0
    )
    if code != 0:
        detail = text.strip()
        # VMP(仮想マシンプラットフォーム)無効で VM 生成に失敗する典型(HCS_E_SERVICE_NOT_AVAILABLE/
        # 「必要な機能がインストールされていない」)。feature_ready の検出を擦り抜けた場合の多層防御として、
        # 原因に即した再有効化の案内に置き換える(生の HCS エラーをそのまま見せない)。
        low = detail.lower()
        if (
            "hcs_e_service_not_available" in low
            or "service_not_available" in low
            or "必要な機能がインストールされていない" in detail
            or "enablevirtualization" in low
        ):
            raise EngineError(
                "WSL2 の仮想化機能(仮想マシン プラットフォーム)が有効になっていません。"
                "ダウンロード管理の「WSL2を自動セットアップ」を実行し、PC を再起動してから"
                "再度 ZONOS2 を導入してください。"
            )
        raise EngineError(f"WSL ディストロ({name})の作成に失敗しました: {detail}")


async def unregister_distro(name: str) -> None:
    """専用 WSL ディストロを登録解除して削除する(`wsl --unregister`、管理者不要)。

    存在しない場合のエラーは無視する(冪等)。
    """
    await _capture(["wsl", "--unregister", name], timeout=120.0)
