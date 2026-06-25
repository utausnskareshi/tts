// VOICEVOX ENGINE(単体)の自動ダウンロード UI(ダウンロード管理画面内)。
// 公式 GUI エディタは不要で、エンジン本体だけを GitHub から自動取得する。
// 起動・停止は『1エンジン運用』のためホーム画面のランチャに一元化したので、ここでは行わない
// (この画面は DL/削除のみ)。CPU版/GPU版は利用者が選択する。

import { useEffect, useState } from "react";

import { api } from "../../api/client";
import { clearEngineDraft } from "../../store/engineDraft";
import { useEngineStore } from "../../store/engines";

// 版ごとの概算ダウンロードサイズ(目安表示用。実サイズはリリースで変動)。
const SIZE_HINT: Record<string, string> = { cpu: "約1.8GB", gpu: "約2.4GB" };

function formatBytes(n: number): string {
  if (n <= 0) return "0 MB";
  const gb = n / (1024 * 1024 * 1024);
  if (gb >= 1) return `${gb.toFixed(1)} GB`;
  return `${Math.round(n / (1024 * 1024))} MB`;
}

export function VoicevoxSetup() {
  const [variant, setVariant] = useState<string>("cpu");
  const [consent, setConsent] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // install 直後に installing=false を観測してもポーリングを起動するためのローカルフラグ。
  // backend は背景タスクで lock 取得時に installing を立てるため、install 直後の単発 refresh では
  // まだ false のことがあり、installing だけを起動条件にすると進捗ポーリングが起動せず固着しうる。
  const [started, setStarted] = useState(false);
  // 連打による二重要求と409表示を防ぐ送信中ガード。
  const [submitting, setSubmitting] = useState(false);
  // VOICEVOX 状態は全画面共有の store を真実源にする(ホームの起動ボタン即時表示と整合)。
  const vv = useEngineStore((s) => s.voicevox);
  const refreshVoicevox = useEngineStore((s) => s.refreshVoicevox);
  // 状態変化(導入/削除)を汎用 status / 起動中状態へも反映する。
  const refreshEngine = useEngineStore((s) => s.refreshStatus);
  const refreshActive = useEngineStore((s) => s.refreshActive);

  useEffect(() => {
    void refreshVoicevox();
  }, [refreshVoicevox]);

  // セットアップ(DL/展開)中のみ 1.5 秒間隔で進捗を取得する。setInterval は自走するため、
  // 取得が一時的に失敗しても固着しない。完了(installing=false)で本 effect が解除される。
  useEffect(() => {
    // installing がまだ立っていなくても、download() 成功直後(started=true)はポーリングを起動する。
    if (!vv?.installing && !started) return;
    const id = setInterval(() => void refreshVoicevox(), 1500);
    return () => clearInterval(id);
  }, [vv?.installing, started, refreshVoicevox]);

  // 終端(完了 or エラー)を観測したらローカルの起動フラグを下ろす。
  // 以後は installing による既存の停止経路に委ねる(二重の起動条件を残さない)。
  useEffect(() => {
    if (started && (vv?.installed || vv?.error)) setStarted(false);
  }, [started, vv?.installed, vv?.error]);

  const download = async () => {
    setError(null);
    setSubmitting(true);
    try {
      // ダウンロード+展開のみ(起動はしない)。進捗は installing のポーリングで反映する。
      await api.voicevoxInstall(variant);
      // install 直後の単発 refresh では installing がまだ false のことがあるため、
      // ローカルフラグでポーリングを確実に起動させる(起動順序の非保証を吸収)。
      setStarted(true);
      await refreshVoicevox();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setSubmitting(false);
    }
  };

  const uninstall = async () => {
    if (!window.confirm("ダウンロード済みの VOICEVOX エンジンを削除します。よろしいですか？")) return;
    setError(null);
    try {
      await api.voicevoxUninstall(); // 起動中なら backend が停止してから削除する
      // エンジン削除時に古い下書き(参照パス等)を破棄する(再導入時の誤復元防止)。
      clearEngineDraft("voicevox");
      await refreshVoicevox();
      void refreshEngine("voicevox");
      void refreshActive(); // 起動中だった場合にアイドルへ戻す(ホーム/サイドバーの整合)
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    }
  };

  if (!vv) {
    return (
      <p className="muted small" style={{ marginTop: 8 }}>
        VOICEVOX エンジンの状態を確認中…
      </p>
    );
  }

  const variants = vv.variants.length
    ? vv.variants
    : [
        { key: "cpu", label: "CPU版", use_gpu: false },
        { key: "gpu", label: "GPU版(NVIDIA)", use_gpu: true },
      ];

  return (
    <div className="panel" style={{ marginTop: 8 }}>
      <div className="card-title">VOICEVOX エンジンの自動ダウンロード</div>
      <p className="muted small">
        公式エディタ(インストーラ)は不要です。エンジン本体だけを自動でダウンロードします。
        <strong>起動・停止はホーム画面</strong>から行います。
        キャラクター音声の利用にはクレジット表記が必要です(出力時に自動付与されます)。
      </p>

      {vv.installing ? (
        // セットアップ中: 進捗バー
        <div style={{ marginTop: 8 }}>
          <div
            className="progress"
            role="progressbar"
            aria-label="VOICEVOX セットアップ進捗"
            aria-valuenow={Math.round(vv.progress * 100)}
            aria-valuemin={0}
            aria-valuemax={100}
          >
            <div className="progress-bar" style={{ width: `${Math.round(vv.progress * 100)}%` }} />
          </div>
          <div className="muted small" aria-live="polite">
            {vv.message || "準備中…"}（このウィンドウを閉じても処理は継続します）
          </div>
        </div>
      ) : vv.installed ? (
        // 導入済み(起動・停止はホーム画面)
        <div className="stack" style={{ marginTop: 8 }}>
          <div className="row">
            <span className="badge installed">
              導入済み{vv.installed_variant ? `（${vv.installed_variant.toUpperCase()}版）` : ""}
            </span>
            <button onClick={uninstall}>削除</button>
            {vv.disk_bytes > 0 && <span className="muted small">{formatBytes(vv.disk_bytes)}</span>}
          </div>
          <p className="muted small">起動はホーム画面で「VOICEVOX」を選んで「起動」してください。</p>
        </div>
      ) : (
        // 未導入: 版選択 + 同意 + ダウンロード
        <div className="stack" style={{ marginTop: 8 }}>
          <div className="row" style={{ flexWrap: "wrap" }}>
            {variants.map((v) => (
              <label key={v.key} className="row" style={{ gap: 4 }}>
                <input
                  type="radio"
                  name="vv-variant"
                  checked={variant === v.key}
                  onChange={() => setVariant(v.key)}
                />
                {v.label}
                <span className="muted small">（{SIZE_HINT[v.key] ?? ""}）</span>
              </label>
            ))}
          </div>
          <p className="muted small">
            CPU版はVRAMを使わず軽量、GPU版はNVIDIA GPUで高速ですが 8GB VRAM を重量エンジンと共有します。
          </p>
          <label className="row" style={{ gap: 6 }}>
            <input type="checkbox" checked={consent} onChange={(e) => setConsent(e.target.checked)} />
            <span className="small">
              VOICEVOX のエンジン・キャラクターの利用規約（クレジット表記が必要）に同意します。
            </span>
          </label>
          <div className="row">
            <button
              className="primary"
              onClick={download}
              disabled={!consent || submitting || vv?.installing}
            >
              ダウンロード（{SIZE_HINT[variant] ?? ""}）
            </button>
          </div>
        </div>
      )}

      {(error || vv.error) && <p className="error">{error ?? vv.error}</p>}
    </div>
  );
}
