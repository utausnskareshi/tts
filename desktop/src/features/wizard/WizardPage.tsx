// 初回ガイド。ハードウェア(GPU/VRAM)・ffmpeg・WSL を検出し、利用できるエンジンを案内する。

import { useEffect, useRef, useState } from "react";
import { Link } from "react-router-dom";

import { api } from "../../api/client";
import { useEngineStore } from "../../store/engines";
import type { Diagnostics, EngineInfo, WslStatus } from "../../types";

interface Fit {
  ok: boolean;
  note: string;
}

export function WizardPage() {
  const engines = useEngineStore((s) => s.engines);
  const statuses = useEngineStore((s) => s.statuses);
  const loadEngines = useEngineStore((s) => s.loadEngines);
  const refreshStatus = useEngineStore((s) => s.refreshStatus);
  // エンジン一覧の取得失敗/読込状態は store 側に格納されるため購読する
  // (loadEngines は例外を投げず store.error に格納するだけなので、未購読だと無言になる)。
  const engineError = useEngineStore((s) => s.error);
  const enginesLoading = useEngineStore((s) => s.loading);
  const [diag, setDiag] = useState<Diagnostics | null>(null);
  // WSL2 の利用可否は専用ディストロ方式に合わせ、診断の wsl_available(既定ディストロへの
  // `wsl -- true`)ではなく wsl-status の feature_ready(WSL2 機能の有無)で判定する。
  // こうしないと、WSL2 有効・既定ディストロ未登録の環境で「未導入」と誤案内し、実際は可能な
  // ZONOS2 セットアップ案内(ダウンロード管理)を隠してしまう(ダウンロード画面との不整合)。
  const [wsl, setWsl] = useState<WslStatus | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (engines.length === 0) void loadEngines();
  }, [engines.length, loadEngines]);

  // エンジン一覧が既にロード済み(他画面経由)だと loadEngines は二重ロード抑止で走らず、
  // http_server エンジンの起動状態(run_state)が古いまま「すぐ利用可」と誤注記される。
  // その「プリロード済みで本画面の loadEngines が走らない」場合のみ、マウント時に1回だけ
  // 全エンジンの状態を最新化する。初回ロード経由なら loadEngines が全件 refreshStatus 済みのため、
  // engines 参照変化に追従して都度再取得する旧実装の二重取得を避ける。
  const preloadedRef = useRef(engines.length > 0);
  useEffect(() => {
    if (!preloadedRef.current) return; // 未ロードなら loadEngines 側の取得に委ねる
    engines.forEach((e) => void refreshStatus(e.id));
    // マウント時のプリロード済み一覧に対して1回だけ実行する(以降の engines 変化では再取得しない)。
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // 診断・WSL状態は副作用(NVML 初期化・WSL サブプロセス起動)を伴うため初回マウント時のみ取得する。
  // エンジンのロード完了で engines.length が変化しても再フェッチしない(二重取得の防止)。
  useEffect(() => {
    api
      .diagnostics()
      .then(setDiag)
      .catch((e) => setError(e instanceof Error ? e.message : String(e)));
    // WSL状態の取得失敗は致命的でない(WSL2 行を「確認中/不可」に倒すだけ)。画面全体のエラーにはしない。
    api
      .wslStatus()
      .then(setWsl)
      .catch(() => setWsl({ feature_ready: false, distro_registered: false, distro_name: "" }));
  }, []);

  // WSL2 機能が利用可能か(取得前/失敗時は false に倒す)。
  const wslReady = wsl?.feature_ready ?? false;

  const totalVram = diag?.gpu?.total_mb ?? 0;
  // ZONOS2 が VRAM 的に収まるか(収まらない環境では WSL 導入を勧めても結局動かないため案内を出さない)。
  const zonos2 = engines.find((e) => e.id === "zonos2");
  const zonos2VramFits = !zonos2?.approx_vram_mb || zonos2.approx_vram_mb <= totalVram;

  const assess = (e: EngineInfo): Fit => {
    if (!e.requires_gpu) {
      // VOICEVOX(http_server)はアプリがダウンロード・起動を管理する(ダウンロード管理画面)。
      // ハードウェア的には常に動作可(◎)だが、起動状態を run_state(ヘルスチェック由来)で注記し、
      // 未起動を「すぐ利用可」と誤案内しない(http_server の installed は常に false のため)。
      if (e.runtime === "http_server") {
        const ready = statuses[e.id]?.run_state === "ready";
        return {
          ok: true,
          note: ready ? "GPU不要・起動中で利用可" : "GPU不要・ダウンロード/起動が必要",
        };
      }
      return { ok: true, note: "GPU不要・すぐ利用可" };
    }
    if (!diag?.gpu) return { ok: false, note: "NVIDIA GPU が必要" };
    // VRAM 不足は WSL の有無より根本的なブロッカーなので先に判定する。
    // (8GB機の ZONOS2 等で、真因の VRAM 不足を「WSL2 が必要」が隠してしまうのを防ぐ。)
    if (e.approx_vram_mb && e.approx_vram_mb > totalVram) {
      return { ok: false, note: `VRAM不足（${e.approx_vram_mb}MB必要）` };
    }
    if (e.id === "zonos2") {
      // WSL2 状態が未取得(null)の間は「不可」と断定せず「確認中」に倒す
      // (ハードウェア行・セットアップ案内パネルの null 表示と整合させ、初期フラッシュを防ぐ)。
      if (wsl === null) return { ok: false, note: "WSL2 を確認中…" };
      if (!wslReady) return { ok: false, note: "WSL2 が必要" };
    }
    if (e.approx_vram_mb && e.approx_vram_mb > totalVram * 0.95) {
      return { ok: true, note: "動作可（VRAMがやや厳しい）" };
    }
    return { ok: true, note: "動作可" };
  };

  return (
    <div className="page">
      <h1>初回ガイド</h1>
      <p className="muted">お使いの環境を確認し、利用できるエンジンをご案内します。</p>
      {error && <p className="error">{error}</p>}
      {!diag && !error && <p>読み込み中…</p>}

      {diag && (
        <>
          <section className="panel">
            <h2>ハードウェア・環境</h2>
            <div className="stack">
              {diag.gpu ? (
                <div>
                  GPU: {diag.gpu.name}（VRAM {diag.gpu.total_mb} MB）
                </div>
              ) : (
                <div className="muted">GPU: NVIDIA GPU 未検出（CPU動作のVOICEVOXは利用可）</div>
              )}
              <div>
                ffmpeg:{" "}
                {diag.ffmpeg_available
                  ? "✓ 利用可能"
                  : "✗ 未検出 — 合成は可能ですが mp3/flac 出力・音量正規化・無音トリム等の後処理は使えません（WAV出力のみ）。ffmpeg を導入し PATH を通してください"}
              </div>
              <div>
                WSL2:{" "}
                {!wsl
                  ? "確認中…"
                  : wslReady
                    ? "✓ 利用可能"
                    : zonos2VramFits
                      ? "✗ 未導入（ZONOS2に必要）"
                      : "✗ 未導入"}
              </div>
            </div>
          </section>

          <section className="panel">
            <h2>エンジンの適合状況</h2>
            <table className="table">
              <thead>
                <tr>
                  <th>エンジン</th>
                  <th>必要環境</th>
                  <th>判定</th>
                </tr>
              </thead>
              <tbody>
                {engines.length > 0 ? (
                  engines.map((e) => {
                    const fit = assess(e);
                    return (
                      <tr key={e.id}>
                        <td>{e.name}</td>
                        <td className="muted small">
                          {e.requires_gpu ? `GPU ${e.approx_vram_mb ?? "?"}MB` : "CPU"}
                        </td>
                        <td>
                          {fit.ok ? "◎ " : "— "}
                          {fit.note}
                        </td>
                      </tr>
                    );
                  })
                ) : (
                  // エンジン取得に失敗/空のときに無言の空テーブルにならないようフォールバックを出す。
                  <tr>
                    <td colSpan={3} className="muted">
                      {enginesLoading
                        ? "エンジン情報を読み込み中…"
                        : (engineError ?? "エンジン情報を読み込めませんでした")}
                    </td>
                  </tr>
                )}
              </tbody>
            </table>
          </section>

          {/* エンジン一覧が未取得/失敗(engines 空)のときは zonos2 の VRAM 適合を確認できないため、
              案内は出さない(engines.length > 0 で確定後のみ表示し、不確かな WSL 導入誘導を防ぐ)。 */}
          {wsl && !wslReady && engines.length > 0 && zonos2VramFits && (
            <section className="panel">
              <h2>ZONOS2 を使うには（WSL2 のセットアップ）</h2>
              <p className="muted small">
                ダウンロード管理の ZONOS2 にある「WSL2を自動セットアップ」から、WSL2 の有効化
                （管理者の許可＋PC再起動）と ZONOS2 の導入を、案内に沿って進められます。
              </p>
            </section>
          )}

          <Link className="card" to="/downloads" style={{ display: "inline-block", marginTop: 8 }}>
            → ダウンロード管理でエンジンを導入する
          </Link>
        </>
      )}
    </div>
  );
}
