// バックエンド(FastAPI)と通信する型付きAPIクライアント。
//
// Tauri 内で動作する場合は Rust コマンド `backend_base_url` からベースURLを取得し、
// ブラウザ(開発時のVite単体)では既定の 127.0.0.1:8769 を用いる。

import { invoke } from "@tauri-apps/api/core";

import type {
  AudioQuery,
  BatchResult,
  ClonePreset,
  Diagnostics,
  EngineInfo,
  EngineStatus,
  GpuInfo,
  LibraryItem,
  NarrateResult,
  PronunciationEntry,
  SynthesisRequest,
  SynthesisResult,
  SynthesisSegment,
  Voice,
  VoicevoxStatus,
  WslPrereqReport,
  WslStatus,
} from "../types";

/** Tauri の WebView 上で動作しているかを判定する。 */
export function inTauri(): boolean {
  return typeof window !== "undefined" && "__TAURI_INTERNALS__" in window;
}

let cachedBase: string | null = null;

/** バックエンドのベースURLを解決する(初回のみ取得してキャッシュ)。 */
export async function getBaseUrl(): Promise<string> {
  if (cachedBase) return cachedBase;
  if (inTauri()) {
    try {
      cachedBase = await invoke<string>("backend_base_url");
      return cachedBase;
    } catch {
      // 取得に失敗した場合は既定値にフォールバックする。
    }
  }
  cachedBase = "http://127.0.0.1:8769";
  return cachedBase;
}

/** バックエンド到達不能(fetch 自体の失敗)を、原因を保持した日本語エラーへ変換する。
 *  Error(message, {cause}) は tsconfig の lib 依存で不可のため、cause は代入で付与する。 */
function connError(base: string, cause: unknown): Error {
  const err = new Error(
    `バックエンド(${base})に接続できません。アプリの初期化中か、サービスが停止している可能性があります。`,
  );
  (err as Error & { cause?: unknown }).cause = cause;
  return err;
}

/** クエリ文字列を組み立てる(undefined/null は除外)。 */
function buildQuery(params?: Record<string, unknown>): string {
  if (!params) return "";
  const sp = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value !== undefined && value !== null) sp.set(key, String(value));
  }
  const s = sp.toString();
  return s ? `?${s}` : "";
}

/** 共通の fetch ラッパー。エラー時は意味のあるメッセージで例外を送出する。 */
async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const base = await getBaseUrl();
  // 配布版の同梱バックエンド(onefile)は起動直後に展開・listen 開始まで数秒の未準備窓がある。
  // その間の接続失敗(fetch 例外)を即エラーにせず短時間リトライする。ただし非冪等な書込
  // (POST/PUT/PATCH/DELETE)は二重実行(例: 音声の二重生成)を避けるためリトライしない。
  const method = (init?.method ?? "GET").toUpperCase();
  const retriable = method === "GET" || method === "HEAD";
  const maxAttempts = retriable ? 6 : 1;
  let res: Response | null = null;
  let lastErr: unknown;
  for (let attempt = 0; attempt < maxAttempts; attempt++) {
    try {
      res = await fetch(`${base}${path}`, {
        headers: { "Content-Type": "application/json" },
        ...init,
      });
      break;
    } catch (e) {
      // fetch 自体の失敗 = ネットワーク到達不能(バックエンド未起動/初期化中など)。
      lastErr = e;
      if (attempt < maxAttempts - 1) await new Promise((r) => setTimeout(r, 800));
    }
  }
  if (res === null) throw connError(base, lastErr);
  if (!res.ok) {
    const text = await res.text();
    throw new Error(`APIエラー ${res.status}: ${text}`);
  }
  const contentType = res.headers.get("content-type") ?? "";
  if (!contentType.includes("application/json")) {
    // 200系で本文が JSON でない場合(将来の 204 No Content や空応答)は undefined を返す契約。
    // 現状の全エンドポイントは JSON を返すため到達しない防御コード。
    // ここでの `undefined as T` は戻り型を T のまま欺くアンセーフキャストだが、
    // 未到達であること・契約を上記で明示し、シグネチャ(T | undefined への拡張)は変えない。
    return undefined as T;
  }
  // 本文が JSON を名乗りつつ破損/途中切れの場合、res.json() は生の SyntaxError(英語)を送出する。
  // 他のエラー経路(connError / 非ok)と一貫させ、日本語化した Error に正規化して再送出する(握りつぶさない)。
  // Error(message, {cause}) は tsconfig の lib 依存で不可のため、connError と同じく cause は代入で付与する。
  try {
    return (await res.json()) as T;
  } catch (e) {
    const err = new Error(
      `サーバ応答の解析に失敗しました（${base}${path}）。アプリの初期化中か、応答が不完全な可能性があります。`,
    );
    (err as Error & { cause?: unknown }).cause = e;
    throw err;
  }
}

export const api = {
  listEngines: () => request<EngineInfo[]>("/engines"),
  getEngine: (id: string) => request<EngineInfo>(`/engines/${id}`),
  getStatus: (id: string) => request<EngineStatus>(`/engines/${id}/status`),
  getVoices: (id: string) => request<Voice[]>(`/engines/${id}/voices`),
  accentQuery: (id: string, body: { text: string; voice_id: string; is_kana?: boolean }) =>
    request<AudioQuery>(`/engines/${id}/accent-query`, {
      method: "POST",
      body: JSON.stringify(body),
    }),
  // 2話者モーフィングのブレンド可能な話者ID一覧(targets が null なら非対応/判定不能=フィルタしない)。
  morphableTargets: (id: string, voiceId: string) =>
    request<{ targets: string[] | null }>(
      `/engines/${id}/morphable-targets?voice_id=${encodeURIComponent(voiceId)}`,
    ),
  loadEngine: (id: string) => request<{ ok: boolean }>(`/engines/${id}/load`, { method: "POST" }),
  unloadEngine: (id: string) => request<{ ok: boolean }>(`/engines/${id}/unload`, { method: "POST" }),
  // 現在『起動中』のエンジンID(常に高々1つ。無ければ null)。ホームのランチャ/画面ロックの真実源。
  activeEngine: () => request<{ active_id: string | null }>("/engines/active"),
  // 『常に1エンジン』で対象を起動し他を全停止する(起動確認まで待つ。POSTは非リトライ)。
  activateEngine: (id: string) =>
    request<{ ok: boolean }>(`/engines/${id}/activate`, { method: "POST" }),
  // 起動中エンジンを停止してアイドルに戻す。
  deactivateEngine: () => request<{ ok: boolean }>("/engines/deactivate", { method: "POST" }),
  uninstallEngine: (id: string) => request<{ ok: boolean }>(`/engines/${id}`, { method: "DELETE" }),
  synthesize: (body: SynthesisRequest) =>
    request<SynthesisResult>("/synthesize", { method: "POST", body: JSON.stringify(body) }),
  listLibrary: (params?: { engine_id?: string; query?: string; favorite?: boolean }) =>
    request<LibraryItem[]>(`/library${buildQuery(params)}`),
  getLibraryItem: (id: string) => request<LibraryItem>(`/library/${id}`),
  // ユーザーがネイティブ保存ダイアログで選んだ dest_path へ音声をコピーする。
  saveLibraryItem: (id: string, destPath: string) =>
    request<{ ok: boolean }>(`/library/${id}/save`, {
      method: "POST",
      body: JSON.stringify({ dest_path: destPath }),
    }),
  // クライアント生成テキスト(SRT字幕など)を、ユーザーが選んだ保存先へ UTF-8 で書き込む。
  saveText: (destPath: string, content: string) =>
    request<{ ok: boolean }>("/system/save-text", {
      method: "POST",
      body: JSON.stringify({ dest_path: destPath, content }),
    }),
  deleteLibraryItem: (id: string) => request<{ ok: boolean }>(`/library/${id}`, { method: "DELETE" }),
  updateLibraryItem: (id: string, body: { favorite?: boolean; tags?: string }) =>
    request<LibraryItem>(`/library/${id}`, { method: "PATCH", body: JSON.stringify(body) }),
  gpu: () => request<GpuInfo | null>("/system/gpu"),
  diagnostics: () => request<Diagnostics>("/system/diagnostics"),
  wslCheck: () => request<WslPrereqReport>("/system/wsl-check"),
  wslStatus: () => request<WslStatus>("/system/wsl-status"),
  // WSL2 機能を有効化(管理者昇格・要再起動)。昇格プロセスの起動のみ行う。
  wslInstall: () => request<{ ok: boolean }>("/system/wsl-install", { method: "POST" }),
  // このアプリが導入した WSL2 機能を無効化(管理者UAC・要再起動)。アプリ非導入なら disabled=false。
  wslUninstall: () =>
    request<{ disabled: boolean; reboot_required: boolean }>("/system/wsl-uninstall", {
      method: "POST",
    }),
  // Windows を再起動(UI で確認のうえ呼ぶ)。
  systemReboot: () => request<{ ok: boolean }>("/system/reboot", { method: "POST" }),
  listDictionary: () => request<PronunciationEntry[]>("/dictionary"),
  addDictionary: (body: { surface: string; reading: string; enabled?: boolean }) =>
    request<PronunciationEntry>("/dictionary", { method: "POST", body: JSON.stringify(body) }),
  updateDictionary: (id: string, body: { surface?: string; reading?: string; enabled?: boolean }) =>
    request<PronunciationEntry>(`/dictionary/${id}`, { method: "PATCH", body: JSON.stringify(body) }),
  deleteDictionary: (id: string) =>
    request<{ ok: boolean }>(`/dictionary/${id}`, { method: "DELETE" }),
  listVoiceLibrary: () => request<ClonePreset[]>("/voice-library"),
  addVoiceLibrary: (body: {
    name: string;
    reference_audio_path: string;
    transcript?: string;
    consent_ack: boolean;
  }) => request<ClonePreset>("/voice-library", { method: "POST", body: JSON.stringify(body) }),
  deleteVoiceLibrary: (id: string) =>
    request<{ ok: boolean }>(`/voice-library/${id}`, { method: "DELETE" }),
  // 未参照の参照音声ファイルを片付ける(プリセット登録失敗時のロールバック用、best-effort)。
  cleanupReference: (path: string) =>
    request<{ removed: boolean }>(
      `/uploads/reference?path=${encodeURIComponent(path)}`,
      { method: "DELETE" },
    ),
  synthesizeBatch: (body: {
    segments: SynthesisSegment[];
    gap_ms?: number;
    output_format?: "wav" | "mp3" | "flac";
    mp3_bitrate?: 192 | 320;
    normalize_lufs?: number | null;
    label?: string; // 出力ライブラリの表示名(長文ナレーション等)
  }) => request<BatchResult>("/synthesize-batch", { method: "POST", body: JSON.stringify(body) }),
  // 長文ナレーション(話者固定): 行単位に生成し全区間を同一話者で連結する。基準音声クローンで声を固定。
  narrate: (body: {
    engine_id: string;
    segments: { text: string; pause_after_ms: number }[];
    voice_id?: string | null;
    voice_design_prompt?: string | null;
    language?: string | null;
    seed?: number | null; // 空(null)はサーバが乱数で確定し used_seed で返す
    lock_voice?: boolean; // 全区間を同一話者にする(参照音声クローン)
    clone_preset_id?: string | null; // 保存済みの声(ボイスライブラリのプリセット)を使う
    reference_audio_path?: string | null; // 既存の声を再利用(ナレーションが作成した声のみ)
    reference_transcript?: string | null;
    output_format?: "wav" | "mp3" | "flac";
    mp3_bitrate?: 192 | 320;
    normalize_lufs?: number | null;
    label?: string;
  }) => request<NarrateResult>("/narrate", { method: "POST", body: JSON.stringify(body) }),
  // 音声編集: ライブラリ素材(source_ids)を ffmpeg で編集し、結果を新規ライブラリ項目で返す。
  editorRun: (body: {
    op: string;
    source_ids: string[];
    params?: Record<string, unknown>;
    output_format?: "wav" | "mp3" | "flac";
    mp3_bitrate?: 192 | 320;
  }) => request<LibraryItem>("/editor/run", { method: "POST", body: JSON.stringify(body) }),
  // 分割: 1つの音声を分割位置(秒)で複数のライブラリ項目に切り出す。
  editorSplit: (body: {
    source_id: string;
    points: number[];
    output_format?: "wav" | "mp3" | "flac";
    mp3_bitrate?: 192 | 320;
  }) => request<LibraryItem[]>("/editor/split", { method: "POST", body: JSON.stringify(body) }),
  // VOICEVOX ENGINE(単体)の自動セットアップ。
  voicevoxStatus: () => request<VoicevoxStatus>("/voicevox/status"),
  voicevoxInstall: (variant: string) =>
    request<{ ok: boolean }>("/voicevox/install", {
      method: "POST",
      body: JSON.stringify({ variant }),
    }),
  voicevoxStart: () => request<{ ok: boolean }>("/voicevox/start", { method: "POST" }),
  voicevoxStop: () => request<{ ok: boolean }>("/voicevox/stop", { method: "POST" }),
  voicevoxUninstall: () => request<{ ok: boolean }>("/voicevox", { method: "DELETE" }),
};

/** ライブラリ項目の音声ファイルURL(再生/ダウンロード用)。 */
export async function audioUrl(itemId: string): Promise<string> {
  const base = await getBaseUrl();
  return `${base}/library/${itemId}/audio`;
}

/** エンジンインストールの進捗を受け取るWebSocketのURL。 */
export async function installWsUrl(engineId: string): Promise<string> {
  const base = await getBaseUrl();
  return base.replace(/^http/, "ws") + `/engines/${engineId}/install`;
}

/** クローン用の参照音声をアップロードし、サーバ側パスを返す。 */
export async function uploadReference(file: File): Promise<string> {
  const base = await getBaseUrl();
  const form = new FormData();
  form.append("file", file);
  // Content-Type はブラウザが multipart 境界付きで自動設定するため指定しない。
  let res: Response;
  try {
    res = await fetch(`${base}/uploads/reference`, { method: "POST", body: form });
  } catch (e) {
    throw connError(base, e);
  }
  if (!res.ok) {
    throw new Error(`APIエラー ${res.status}: ${await res.text()}`);
  }
  const data = (await res.json()) as { path: string };
  return data.path;
}

/** 編集用に外部音声を取り込み、ライブラリ項目(engine_id=import)として登録して返す。 */
export async function uploadAudio(file: File): Promise<LibraryItem> {
  const base = await getBaseUrl();
  const form = new FormData();
  form.append("file", file);
  let res: Response;
  try {
    res = await fetch(`${base}/uploads/audio`, { method: "POST", body: form });
  } catch (e) {
    throw connError(base, e);
  }
  if (!res.ok) {
    throw new Error(`APIエラー ${res.status}: ${await res.text()}`);
  }
  return (await res.json()) as LibraryItem;
}
