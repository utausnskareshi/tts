// エンジン一覧と状態を保持する zustand ストア。

import { create } from "zustand";

import { api } from "../api/client";
import type { EngineInfo, EngineStatus, VoicevoxStatus } from "../types";

interface EngineState {
  engines: EngineInfo[];
  statuses: Record<string, EngineStatus>;
  // VOICEVOX単体エンジンの導入状態(ホーム/DL管理で共有)。汎用 status は到達性ベースで
  // 「導入済み・停止中」を表せないため別管理。store にキャッシュし、再訪時の起動ボタンを即時表示する。
  voicevox: VoicevoxStatus | null;
  loading: boolean;
  error: string | null;
  // 『常に1エンジンのみ起動』の中央管理(ホーム画面のランチャ + 画面ロックの真実源)。
  activeId: string | null; // 現在起動中のエンジンID(backend が真実源。無ければ null)
  activating: string | null; // 起動処理中のエンジンID(スピナー表示 + 二重起動防止)
  activateError: string | null; // 起動/停止の失敗メッセージ
  loadEngines: () => Promise<void>;
  refreshStatus: (id: string) => Promise<void>;
  refreshVoicevox: () => Promise<void>;
  refreshActive: () => Promise<void>;
  activate: (id: string) => Promise<boolean>; // 成功で true(呼び出し側が画面遷移)
  deactivate: () => Promise<void>;
}

export const useEngineStore = create<EngineState>((set, get) => ({
  engines: [],
  statuses: {},
  voicevox: null,
  loading: false,
  error: null,
  activeId: null,
  activating: null,
  activateError: null,

  loadEngines: async () => {
    // 同時並行の二重ロードを抑止する。
    if (get().loading) return;
    set({ loading: true, error: null });
    try {
      const engines = await api.listEngines();
      set({ engines });
      // 各エンジンの状態＋VOICEVOX単体状態も並行取得する。完了するまで loading を維持する。
      await Promise.all([
        ...engines.map((e) => get().refreshStatus(e.id)),
        get().refreshVoicevox(),
      ]);
      await get().refreshActive();
      set({ loading: false });
    } catch (e) {
      set({ loading: false, error: e instanceof Error ? e.message : String(e) });
    }
  },

  refreshStatus: async (id: string) => {
    try {
      const status = await api.getStatus(id);
      set((s) => ({ statuses: { ...s.statuses, [id]: status } }));
    } catch (e) {
      // 状態取得の失敗は致命的でない(UI全体のエラーにはしない)が、握りつぶさず
      // 観測できるよう警告を残す。バックエンド全断は listEngines 失敗で別途通知される。
      console.warn(`エンジン[${id}]の状態取得に失敗しました:`, e);
    }
  },

  refreshVoicevox: async () => {
    try {
      const vv = await api.voicevoxStatus();
      set({ voicevox: vv });
    } catch (e) {
      // 取得失敗は致命的でない(ホームは未導入表示のまま)。観測用に警告のみ残す。
      console.warn("VOICEVOX状態の取得に失敗しました:", e);
    }
  },

  refreshActive: async () => {
    try {
      const { active_id } = await api.activeEngine();
      set({ activeId: active_id });
    } catch (e) {
      console.warn("起動中エンジンの取得に失敗しました:", e);
    }
  },

  activate: async (id: string) => {
    // 既に起動処理中なら二重実行しない(起動は時間がかかるため)。
    if (get().activating) return false;
    set({ activating: id, activateError: null });
    try {
      // backend が他エンジンを全停止→対象を起動→起動確認まで行う(完了まで待つ)。
      await api.activateEngine(id);
      set({ activeId: id, activating: null });
      await get().refreshStatus(id);
      return true;
    } catch (e) {
      // 起動失敗(VRAM不足・未導入・起動確認失敗など)。実際の起動状態を取り直す
      // (他停止は済み・対象は失敗、の中途状態を正しく反映する)。
      set({ activating: null, activateError: e instanceof Error ? e.message : String(e) });
      await get().refreshActive();
      return false;
    }
  },

  deactivate: async () => {
    set({ activateError: null });
    try {
      await api.deactivateEngine();
    } catch (e) {
      set({ activateError: e instanceof Error ? e.message : String(e) });
    } finally {
      await get().refreshActive();
    }
  },
}));
