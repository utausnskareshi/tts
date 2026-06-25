// ダウンロード管理画面。エンジンごとにインストール/削除し、進捗を表示する。
// 進捗・実行中フラグは useDownloadStore(module-level)に保持するため、別画面へ切り替えて戻っても
// 「インストール中…」「削除中…」の状態が保持される(画面の再マウントで揮発しない)。

import { useEffect, useState } from "react";

import { api } from "../../api/client";
import { useDownloadStore } from "../../store/downloads";
import { useEngineStore } from "../../store/engines";
import type { WslStatus } from "../../types";
import { VoicevoxSetup } from "./VoicevoxSetup";

export function DownloadsPage() {
  const { engines, statuses, loadEngines } = useEngineStore();
  // 進捗/実行中フラグは module-level ストアに保持(画面遷移で揮発せず、削除中/DL中の表示を維持)。
  const progress = useDownloadStore((s) => s.progress);
  const install = useDownloadStore((s) => s.install);
  const uninstall = useDownloadStore((s) => s.uninstall);
  // WSL2(ZONOS2 用)の状態。feature_ready=false のときは自動セットアップへ誘導する。
  const [wsl, setWsl] = useState<WslStatus | null>(null);
  const [wslBusy, setWslBusy] = useState(false);
  // 「再起動が必要」状態は画面遷移/再マウントで失わないようセッション内で永続化する
  // (PC再起動でアプリが起動し直すと sessionStorage はクリアされ feature_ready も true になる)。
  const [wslReboot, setWslReboot] = useState(() => sessionStorage.getItem("wslRebootPending") === "1");
  const [wslError, setWslError] = useState<string | null>(null);

  useEffect(() => {
    if (engines.length === 0) void loadEngines();
  }, [engines.length, loadEngines]);

  // WSL ワーカー型エンジン(ZONOS2)の有無を真偽値に正規化する。
  // engines 配列の参照は loadEngines のたびに変わるため、配列そのものを effect の依存に
  // すると wslStatus() が無駄に再取得され、失敗時に wslError を再発生させてしまう。
  // ここで boolean に落とし込み、依存を「有無が変わったときだけ」に限定する。
  const hasWsl = engines.some((e) => e.runtime === "wsl_worker");

  // WSL ワーカー型エンジンの有無が変わったときのみ WSL2 状態を取得する。
  useEffect(() => {
    if (hasWsl) {
      api
        .wslStatus()
        .then(setWsl)
        // 失敗を握りつぶさず通知する。状態不明(wsl===null)の間は ZONOS2 のインストールを
        // fail-closed で抑止する(必ず失敗するインストールを走らせない)。
        .catch((e) =>
          setWslError(
            "WSL2 の状態取得に失敗しました。再読み込みしてください: " +
              (e instanceof Error ? e.message : String(e)),
          ),
        );
    }
  }, [hasWsl]);

  // WSL2 機能を有効化する(管理者昇格・UAC)。完了後は再起動が必要。
  const runWslSetup = async () => {
    setWslBusy(true);
    setWslError(null);
    try {
      await api.wslInstall();
      // 有効化を開始した。再起動を案内する(再マウントでも保持するため永続化)。
      sessionStorage.setItem("wslRebootPending", "1");
      setWslReboot(true);
    } catch (e) {
      setWslError(e instanceof Error ? e.message : String(e));
    } finally {
      setWslBusy(false);
    }
  };

  const doReboot = async () => {
    if (
      !window.confirm(
        "PC を再起動します。よろしいですか？\n保存していない他の作業は先に閉じてください。",
      )
    )
      return;
    try {
      await api.systemReboot();
    } catch (e) {
      setWslError(e instanceof Error ? e.message : String(e));
    }
  };

  return (
    <div className="page">
      <h1>ダウンロード管理</h1>
      <p className="muted">各エンジンを個別に導入・削除できます（導入後はオフラインで動作）。</p>

      <div className="stack" style={{ marginTop: 16 }}>
        {engines.map((e) => {
          const st = statuses[e.id];
          const pr = progress[e.id];
          const installed = st?.install_state === "installed";
          // WSL ワーカー(ZONOS2)で WSL2 機能が未導入なら、先に自動セットアップへ誘導する。
          const isWsl = e.runtime === "wsl_worker";
          // 再起動待ち中(wslReboot)はセットアップボタン/案内を出さず、再起動パネルのみ表示する。
          const wslNeedsSetup = isWsl && wsl !== null && !wsl.feature_ready && !wslReboot;
          // WSL2 が再起動待ち、または機能が未準備の間は、押しても必ず失敗するインストールを抑止する
          // (再起動パネルの真上に有効なインストールボタンが並ぶ矛盾UXを防ぐ)。
          // 状態不明(wsl===null: 取得前/取得失敗)も fail-closed で抑止する(必ず失敗するDLを防ぐ)。
          const wslBlocked = isWsl && (wslReboot || wsl === null || !wsl.feature_ready);
          return (
            <div className="panel" key={e.id}>
              <div className="row spread">
                <div>
                  <div className="card-title">{e.name}</div>
                  <div className="muted small">{e.summary}</div>
                </div>
                {/* VOICEVOX はアプリ管理の単体エンジンのため、上段の汎用ボタン群は出さず
                    下段 VoicevoxSetup パネル(DL/起動/停止/削除)に一本化する。 */}
                {e.id !== "voicevox" && (
                  <div className="row">
                    {wslNeedsSetup ? (
                      <button className="primary" disabled={wslBusy} onClick={runWslSetup}>
                        {wslBusy ? "セットアップ開始中…" : "WSL2を自動セットアップ"}
                      </button>
                    ) : (
                      <button
                        className="primary"
                        disabled={Boolean(pr?.active) || wslBlocked || installed}
                        onClick={() => void install(e.id)}
                      >
                        インストール
                      </button>
                    )}
                    <button
                      disabled={Boolean(pr?.active) || !installed}
                      onClick={() => void uninstall(e.id)}
                    >
                      削除
                    </button>
                  </div>
                )}
              </div>
              <div className="badges">
                {/* VOICEVOX は状態を下段 VoicevoxSetup パネルで表すため、上段の状態バッジは出さない
                    (汎用 http バッジは reachable 基準で『導入済み・停止中』を表現できず矛盾するため)。 */}
                {st && e.id !== "voicevox" && (
                  <span className={`badge ${st.install_state}`}>
                    {installed ? "導入済み" : "未導入"}
                  </span>
                )}
                {e.license && <span className="badge">{e.license}</span>}
                {e.requires_gpu && <span className="badge">GPU {e.approx_vram_mb ?? "?"}MB</span>}
                {e.credit_required && <span className="badge">クレジット表記必要</span>}
              </div>
              {pr?.active && (
                <div>
                  <div
                    className="progress"
                    role="progressbar"
                    aria-label="インストール進捗"
                    aria-valuenow={Math.round(pr.fraction * 100)}
                    aria-valuemin={0}
                    aria-valuemax={100}
                  >
                    <div className="progress-bar" style={{ width: `${Math.round(pr.fraction * 100)}%` }} />
                  </div>
                  <div className="muted small" aria-live="polite">
                    {pr.message}
                  </div>
                </div>
              )}
              {pr?.error && <p className="error">{pr.error}</p>}

              {/* ZONOS2: WSL2 自動セットアップの案内・再起動誘導。 */}
              {isWsl && wslNeedsSetup && !wslReboot && (
                <p className="muted small" style={{ marginTop: 8 }}>
                  ZONOS2 は WSL2(Linux)上で動作します。「WSL2を自動セットアップ」を押すと、
                  管理者の許可（UAC）の確認後に WSL2 を有効化します。完了後に PC の再起動が必要です
                  （アプリ専用の隔離環境を作るため、既存の環境には影響しません）。
                </p>
              )}
              {isWsl && wslReboot && (
                <div className="panel" style={{ marginTop: 8 }}>
                  <div>WSL2 の有効化が完了しました。PC の再起動が必要です。</div>
                  <p className="muted small">
                    再起動後にアプリを起動し直し、もう一度「インストール」を押すと、
                    ZONOS2 の導入（専用環境の作成〜CUDA〜本体）が自動で進みます。
                  </p>
                  <div className="row" style={{ marginTop: 8 }}>
                    <button className="primary" onClick={doReboot}>
                      今すぐ再起動
                    </button>
                    <span className="muted small">後で自分で再起動してもかまいません。</span>
                  </div>
                </div>
              )}
              {isWsl && wslError && <p className="error">{wslError}</p>}

              {/* VOICEVOX: 公式エディタ不要のエンジン単体・自動セットアップ(CPU/GPU選択)。 */}
              {e.id === "voicevox" && <VoicevoxSetup />}
            </div>
          );
        })}
      </div>
    </div>
  );
}
