// 診断・設定画面。GPU/ffmpeg/各エンジンのディスク・VRAM適合性、WSL前提チェックを表示する。

import { useCallback, useEffect, useState } from "react";

import { api } from "../../api/client";
import type { Diagnostics, WslPrereqReport } from "../../types";

export function DiagnosticsPage() {
  const [diag, setDiag] = useState<Diagnostics | null>(null);
  const [error, setError] = useState<string | null>(null);
  // WSL 前提チェック(オンデマンド。WSL起動を伴うため初回は時間がかかる)。
  const [wsl, setWsl] = useState<WslPrereqReport | null>(null);
  const [wslBusy, setWslBusy] = useState(false);
  const [wslError, setWslError] = useState<string | null>(null);

  // 診断取得を関数化し、初回マウントとエラー時の「再試行」の双方から呼べるようにする
  // (起動直後のバックエンド未起動レース・一時的失敗で行き止まりにならないようにする)。
  const loadDiag = useCallback(() => {
    setError(null);
    setDiag(null);
    api
      .diagnostics()
      .then(setDiag)
      .catch((e) => setError(e instanceof Error ? e.message : String(e)));
  }, []);

  useEffect(() => {
    loadDiag();
  }, [loadDiag]);

  const runWslCheck = async () => {
    setWslBusy(true);
    setWslError(null);
    try {
      setWsl(await api.wslCheck());
    } catch (e) {
      setWslError(e instanceof Error ? e.message : String(e));
    } finally {
      setWslBusy(false);
    }
  };

  // GPUに収まらないGPUエンジン(警告対象)。GPU未検出時は判定できないため対象外。
  const overVram = diag?.gpu
    ? diag.engines.filter((e) => e.requires_gpu && !e.vram_fits)
    : [];

  return (
    <div className="page">
      <h1>診断・設定</h1>
      {error && (
        // 動的に挿入されるエラーをスクリーンリーダーへ即時通知する。
        <p className="error" role="alert">
          {error}{" "}
          <button onClick={loadDiag}>再試行</button>
        </p>
      )}
      {!diag && !error && <p>読み込み中…</p>}

      {diag && (
        <>
          <section className="panel">
            <h2>GPU</h2>
            {diag.gpu ? (
              <p>
                {diag.gpu.name} — VRAM {diag.gpu.used_mb} / {diag.gpu.total_mb} MB 使用
                （空き {diag.gpu.free_mb} MB）
              </p>
            ) : (
              <p className="muted">NVIDIA GPU が検出されませんでした。</p>
            )}
            {overVram.length > 0 && diag.gpu && (
              <p className="error" style={{ marginTop: 8 }}>
                ⚠ VRAM不足のおそれ: {overVram.map((e) => e.name).join(", ")} は推定VRAMが搭載量（
                {diag.gpu.total_mb} MB）を超えます。生成が大幅に低速化、または失敗する可能性があります。
              </p>
            )}
          </section>

          <section className="panel">
            <h2>環境</h2>
            <div className="stack">
              <div>ffmpeg: {diag.ffmpeg_available ? "利用可能" : "未検出"}</div>
              <div>WSL2: {diag.wsl_available ? "利用可能" : "未検出"}</div>
              <div>
                データ保存先: <code>{diag.data_dir}</code>
              </div>
              <div>ロード中エンジン: {diag.loaded_engine_ids.join(", ") || "なし"}</div>
            </div>
          </section>

          <section className="panel">
            <h2>エンジンのディスク・VRAM</h2>
            <table className="table">
              <thead>
                <tr>
                  <th>エンジン</th>
                  <th>種別</th>
                  <th>導入</th>
                  <th>使用量</th>
                  <th>推定VRAM</th>
                </tr>
              </thead>
              <tbody>
                {diag.engines.map((e) => (
                  <tr key={e.id}>
                    <td>{e.name}</td>
                    <td>{e.runtime}</td>
                    <td>{e.installed ? "✓" : "—"}</td>
                    <td>{formatBytes(e.disk_bytes)}</td>
                    <td>
                      {e.requires_gpu ? (
                        <>
                          {e.approx_vram_mb ? `${e.approx_vram_mb} MB` : "GPU必須"}
                          {diag.gpu && !e.vram_fits && (
                            <span className="error" style={{ marginLeft: 6 }}>
                              ⚠ 不足
                            </span>
                          )}
                        </>
                      ) : (
                        <span className="muted">—</span>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </section>

          <section className="panel">
            <h2>WSL2 前提チェック（ZONOS2）</h2>
            <p className="muted small">
              ZONOS2 はアプリ専用の WSL2 ディストロ上で動作します。uv / git / build-essential /
              CUDA Toolkit と、WSL から GPU が見えるかを点検します（専用ディストロは
              ダウンロード管理から ZONOS2 を導入すると自動作成されます。初回はWSL起動のため時間がかかります）。
            </p>
            <button className="primary" onClick={runWslCheck} disabled={wslBusy}>
              {wslBusy ? "チェック中…" : "WSLの前提をチェック"}
            </button>
            {wslError && <p className="error" role="alert">{wslError}</p>}
            {wsl && (
              // チェックは時間がかかるため、完了結果をスクリーンリーダーへ通知する。
              <div className="stack" style={{ marginTop: 12 }} role="status" aria-live="polite">
                <table className="table">
                  <tbody>
                    {wsl.items.map((it) => (
                      <tr key={it.key}>
                        <td style={{ width: 32 }}>{it.ok ? "✓" : "✗"}</td>
                        <td>{it.label}</td>
                        <td className="muted small">{it.hint ?? ""}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
                <p className={wsl.all_ok ? "muted" : "error"}>
                  {wsl.all_ok
                    ? "すべての前提が揃っています。"
                    : "未充足の項目があります（上記ヒントの手順で導入してください）。"}
                </p>
              </div>
            )}
          </section>
        </>
      )}
    </div>
  );
}

function formatBytes(b: number): string {
  if (b <= 0) return "0";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let n = b;
  let i = 0;
  while (n >= 1024 && i < units.length - 1) {
    n /= 1024;
    i += 1;
  }
  return `${n.toFixed(1)} ${units[i]}`;
}
