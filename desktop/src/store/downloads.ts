// ダウンロード/削除の進捗を保持する zustand ストア。
//
// 進捗・実行中フラグをコンポーネント外(module-level)へ置くことで、別画面へ切り替えて戻っても
// 「インストール中…」「削除中…」の状態が保持される(DownloadsPage の再マウントで揮発しない)。
// インストールの WebSocket もここで保持し、画面離脱中も進捗の受信・反映を継続する。

import { create } from "zustand";

import { api, installWsUrl } from "../api/client";
import { clearEngineDraft } from "./engineDraft";
import { useEngineStore } from "./engines";

export interface Progress {
  active: boolean; // 実行中(ボタンを無効化し進捗バーを表示)
  fraction: number; // 0..1
  message: string;
  error: string | null;
}

interface DownloadState {
  progress: Record<string, Progress>;
  install: (id: string) => Promise<void>;
  uninstall: (id: string) => Promise<void>;
}

// 進行中インストールの WebSocket(module-level=画面遷移で閉じない)。完了/エラーで自身を閉じる。
const wsMap = new Map<string, WebSocket>();

export const useDownloadStore = create<DownloadState>((set, get) => {
  const setP = (id: string, p: Progress) =>
    set((s) => ({ progress: { ...s.progress, [id]: p } }));

  return {
    progress: {},

    install: async (id) => {
      // 進行中なら二重起動しない(再マウントや連打での重複接続を防ぐ)。
      if (get().progress[id]?.active) return;
      setP(id, { active: true, fraction: 0, message: "接続中…", error: null });
      let url: string;
      try {
        url = await installWsUrl(id);
      } catch (e) {
        setP(id, {
          active: false,
          fraction: 0,
          message: "",
          error: e instanceof Error ? e.message : String(e),
        });
        return;
      }
      const ws = new WebSocket(url);
      wsMap.set(id, ws);
      // 終端(done/error/解析失敗/接続エラー)を受信済みか。これ以降のクローズ等で
      // 状態を二重更新しない(成功表示を切断扱いで上書きするのを防ぐ)ためのフラグ。
      let settled = false;
      ws.onmessage = (ev) => {
        let data: { type: string; fraction?: number; message?: string };
        try {
          data = JSON.parse(ev.data as string) as {
            type: string;
            fraction?: number;
            message?: string;
          };
        } catch {
          settled = true;
          setP(id, { active: false, fraction: 0, message: "", error: "進捗の解析に失敗しました" });
          ws.close();
          return;
        }
        if (data.type === "progress") {
          setP(id, {
            active: true,
            fraction: data.fraction ?? 0,
            message: data.message ?? "",
            error: null,
          });
        } else if (data.type === "done") {
          settled = true;
          setP(id, { active: false, fraction: 1, message: "完了", error: null });
          void useEngineStore.getState().refreshStatus(id);
        } else if (data.type === "error") {
          settled = true;
          setP(id, { active: false, fraction: 0, message: "", error: data.message ?? "エラー" });
        }
      };
      ws.onerror = () => {
        settled = true;
        setP(id, { active: false, fraction: 0, message: "", error: "接続エラー" });
      };
      // done/error を受け取らないままサーバが切断した場合(クラッシュ・タイムアウト等)に、
      // 進捗が active:true のまま固着しボタンが永久無効化されるのを防ぐ。終端受信済みなら何もしない。
      ws.onclose = () => {
        // 同一 id 再入で新 WS に上書きされている場合、古い WS の onclose が新エントリを
        // 誤削除しないよう、自分自身が現エントリのときだけ削除する(キー取り違え防止)。
        if (wsMap.get(id) === ws) wsMap.delete(id);
        if (settled) return;
        settled = true;
        setP(id, { active: false, fraction: 0, message: "", error: "接続が切断されました" });
      };
    },

    uninstall: async (id) => {
      // 進行中なら二重実行しない。
      if (get().progress[id]?.active) return;
      setP(id, { active: true, fraction: 0, message: "削除中…", error: null });
      try {
        await api.uninstallEngine(id);
        // ZONOS2 は、このアプリが導入した WSL2 も一緒に無効化する(管理者UAC・要再起動)。
        // ユーザーが元々持っていた WSL2 や他用途(Docker等)は無効化しない(backend が
        // app_enabled_wsl2 を確認し、未導入なら disabled=false で何もしない)。
        if (id === "zonos2") {
          setP(id, { active: true, fraction: 0, message: "WSL2 を無効化中…", error: null });
          try {
            const r = await api.wslUninstall();
            if (r.disabled && r.reboot_required) {
              // 自動再起動は行わない。以前は confirm→systemReboot で「今すぐ再起動」していたが、
              // 削除操作の流れで PC が勝手に再起動されるのは不評だったため廃止。WSL2 無効化の反映には
              // 再起動が必要だが、タイミングはユーザーに委ね、手動再起動の案内に留める。
              window.alert(
                "ZONOS2 と WSL2 を削除しました。\n" +
                  "WSL2 の無効化を完全に反映するには PC の再起動が必要です。" +
                  "お手数ですが、後でご都合のよいときに手動で再起動してください（今すぐでなくても問題ありません）。",
              );
            }
          } catch (e) {
            // WSL2 無効化の失敗(UAC拒否等)は ZONOS2 削除自体の成功を妨げない。警告にとどめる。
            setP(id, {
              active: false,
              fraction: 0,
              message: "",
              error:
                "ZONOS2 は削除しましたが、WSL2 の無効化に失敗しました（管理者の許可が必要です）: " +
                (e instanceof Error ? e.message : String(e)),
            });
            void useEngineStore.getState().refreshStatus(id);
            return;
          }
        }
        // エンジン削除時に古い下書き(参照パス等)を破棄する(削除済みエンジンの再導入時に
        // 存在しないパス等を誤って復元しないため)。
        clearEngineDraft(id);
        setP(id, { active: false, fraction: 0, message: "", error: null });
        void useEngineStore.getState().refreshStatus(id);
      } catch (e) {
        setP(id, {
          active: false,
          fraction: 0,
          message: "",
          error: e instanceof Error ? e.message : String(e),
        });
      }
    },
  };
});
