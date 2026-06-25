// アプリ全体のレイアウト(サイドバー + メイン)。

import type { ReactNode } from "react";

import { useGenerationStore } from "../store/generation";
import { Sidebar } from "./Sidebar";

export function Layout({ children }: { children: ReactNode }) {
  // 生成・編集の実行中は、どの画面にいても分かるよう共通バナーを表示する。
  const active = useGenerationStore((s) => s.active);
  return (
    <div className="app-shell">
      <Sidebar />
      <main className="app-main">
        {active && (
          <div
            role="status"
            aria-live="polite"
            style={{
              position: "sticky",
              top: 0,
              zIndex: 20,
              marginBottom: 12,
              padding: "8px 12px",
              borderRadius: 8,
              background: "var(--accent-soft)",
              border: "1px solid var(--accent)",
              color: "var(--text)",
              fontSize: 14,
            }}
          >
            ⚙ {active} — VRAM保護のため、完了まで他の生成・編集はできません。
          </div>
        )}
        {children}
      </main>
    </div>
  );
}
