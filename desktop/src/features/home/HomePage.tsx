// ホーム(ダッシュボード兼エンジンランチャ)。
// 『常に1つのエンジンだけ起動』を中央管理する。エンジンを選んで「起動」すると、
// 他の起動中エンジンを停止→対象を起動→起動確認まで行い(backend の activate)、その画面へ遷移する。
// 起動中以外のエンジン画面はサイドバー/ルートガードでロックされる。

import { useEffect } from "react";
import { Link, useNavigate } from "react-router-dom";

import { useEngineStore } from "../../store/engines";
import type { EngineInfo } from "../../types";

export function HomePage() {
  const navigate = useNavigate();
  const engines = useEngineStore((s) => s.engines);
  const statuses = useEngineStore((s) => s.statuses);
  const loading = useEngineStore((s) => s.loading);
  const error = useEngineStore((s) => s.error);
  const activeId = useEngineStore((s) => s.activeId);
  const activating = useEngineStore((s) => s.activating);
  const activateError = useEngineStore((s) => s.activateError);
  const loadEngines = useEngineStore((s) => s.loadEngines);
  const refreshActive = useEngineStore((s) => s.refreshActive);
  const activate = useEngineStore((s) => s.activate);
  const deactivate = useEngineStore((s) => s.deactivate);
  // VOICEVOX の導入有無は専用状態(run.exe 展開済みか)で判定する。汎用 status は到達性ベースで
  // 「導入済み・停止中」を表現できないため、store にキャッシュした voicevox 状態を使う。
  // store 参照なので再訪時は即座に確定し、起動ボタンの表示が遅れない(別フェッチの待ちが無い)。
  const vv = useEngineStore((s) => s.voicevox);
  const refreshVoicevox = useEngineStore((s) => s.refreshVoicevox);

  useEffect(() => {
    void loadEngines();
    void refreshActive();
    void refreshVoicevox();
  }, [loadEngines, refreshActive, refreshVoicevox]);

  // 導入済みか(未導入ならダウンロード管理へ誘導し、起動ボタンは出さない)。
  const isInstalled = (e: EngineInfo): boolean =>
    e.id === "voicevox" ? Boolean(vv?.installed) : statuses[e.id]?.install_state === "installed";

  const onActivate = async (id: string) => {
    const ok = await activate(id);
    if (ok) navigate(`/engine/${id}`); // 起動確認できたらそのエンジンの画面へ
  };

  return (
    <div className="page">
      <h1>ホーム</h1>
      <p className="muted">
        ローカルで動作するTTSエンジンで、高品質な日本語音声を作成できます。
        <br />
        音声生成は<strong>一度に1つのエンジンだけ</strong>起動できます。使うエンジンを選んで「起動」してください
        （起動中のエンジン以外の画面は選べません）。
      </p>

      {loading && engines.length === 0 && <p>読み込み中…</p>}
      {error && <p className="error">バックエンドに接続できません: {error}</p>}
      {activateError && <p className="error">{activateError}</p>}

      <div className="card-grid">
        {engines.map((e) => {
          const installed = isInstalled(e);
          const isActive = activeId === e.id;
          const isActivatingThis = activating === e.id;
          // 別エンジンの起動処理中は、取り違え・競合を防ぐため全カードの操作を無効化する。
          const busy = activating !== null;
          return (
            <div key={e.id} className="card" aria-current={isActive ? "true" : undefined}>
              <div className="card-title">
                {e.name}
                {e.id === "zonos2" && (
                  <span className="small" style={{ color: "#e5484d", marginLeft: 8 }}>
                    ※実機未検証
                  </span>
                )}
              </div>
              <div className="muted small">{e.summary}</div>
              <div className="badges">
                <span className="badge">{runtimeLabel(e.runtime)}</span>
                {e.requires_gpu && (
                  <span className="badge">GPU {e.approx_vram_mb ?? "?"}MB</span>
                )}
                {isActive ? (
                  <span className="badge installed">起動中</span>
                ) : (
                  <span className="badge">{installed ? "導入済み・停止中" : "未導入"}</span>
                )}
              </div>
              <div className="row" style={{ marginTop: 8 }}>
                {!installed ? (
                  <Link to="/downloads">ダウンロード管理から導入</Link>
                ) : isActive ? (
                  <>
                    <button className="primary" onClick={() => navigate(`/engine/${e.id}`)}>
                      この画面を開く
                    </button>
                    <button onClick={() => void deactivate()} disabled={busy}>
                      停止
                    </button>
                  </>
                ) : (
                  <button className="primary" disabled={busy} onClick={() => void onActivate(e.id)}>
                    {isActivatingThis ? "起動中…" : "起動"}
                  </button>
                )}
              </div>
              {isActivatingThis && (
                <p className="muted small" aria-live="polite">
                  起動とモデルの読み込みを行っています（GPUエンジンは数十秒かかることがあります）…
                </p>
              )}
            </div>
          );
        })}
      </div>
    </div>
  );
}

function runtimeLabel(r: string): string {
  switch (r) {
    case "http_server":
      return "外部エンジン";
    case "py_worker":
      return "Pythonワーカー";
    case "wsl_worker":
      return "WSL2";
    default:
      return r;
  }
}
