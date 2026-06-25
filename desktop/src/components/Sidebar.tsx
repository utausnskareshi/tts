// 左サイドのナビゲーション。エンジン一覧はストアから動的に生成する。

import { useEffect } from "react";
import { NavLink } from "react-router-dom";

import { useEngineStore } from "../store/engines";

export function Sidebar() {
  const engines = useEngineStore((s) => s.engines);
  const activeId = useEngineStore((s) => s.activeId);
  const loadEngines = useEngineStore((s) => s.loadEngines);
  const refreshActive = useEngineStore((s) => s.refreshActive);

  // 初回ロード用 effect。エンジン一覧が未取得(0件)のときだけ取得する。
  // refreshActive と同居させると loadEngines 完了で engines.length が 0→N に変わるたび
  // effect が再実行され refreshActive が重複呼び出しされていたため、関心ごとに分離する。
  useEffect(() => {
    if (engines.length === 0) void loadEngines();
  }, [engines.length, loadEngines]);

  // 起動中エンジン(activeId)取得用 effect。マウント時に1回だけ実行する。
  // engines.length とは無関係なので依存配列に含めず、不要な重複実行を防ぐ。
  useEffect(() => {
    void refreshActive();
  }, [refreshActive]);

  return (
    <aside className="sidebar">
      <div className="sidebar-title">TTS Voice Studio</div>
      <nav>
        <NavLink to="/" end className="nav-link">
          ホーム
        </NavLink>

        <div className="nav-section">エンジン</div>
        {engines.map((e) => {
          // 『常に1エンジンのみ』。起動中エンジン以外の生成画面はロック(選択・表示不可)。
          // ホーム画面から起動すると解放される。
          const locked = activeId !== e.id;
          return locked ? (
            <span
              key={e.id}
              className="nav-link"
              aria-disabled="true"
              title="このエンジンは起動していません。ホーム画面から起動してください。"
              style={{ opacity: 0.4, cursor: "not-allowed", pointerEvents: "none" }}
            >
              {e.name}
            </span>
          ) : (
            <NavLink key={e.id} to={`/engine/${e.id}`} className="nav-link">
              {e.name}
            </NavLink>
          );
        })}

        <div className="nav-section">制作</div>
        <NavLink to="/narration" className="nav-link">
          長文ナレーション
        </NavLink>
        <NavLink to="/project" className="nav-link">
          プロジェクト
        </NavLink>
        <NavLink to="/compare" className="nav-link">
          A/B比較
        </NavLink>
        <NavLink to="/audio-edit" className="nav-link">
          音声ファイル編集
        </NavLink>

        <div className="nav-section">管理</div>
        <NavLink to="/wizard" className="nav-link">
          初回ガイド
        </NavLink>
        <NavLink to="/downloads" className="nav-link">
          ダウンロード管理
        </NavLink>
        <NavLink to="/library" className="nav-link">
          出力ライブラリ
        </NavLink>
        <NavLink to="/voice-library" className="nav-link">
          ボイスライブラリ
        </NavLink>
        <NavLink to="/dictionary" className="nav-link">
          発音辞書
        </NavLink>
        <NavLink to="/diagnostics" className="nav-link">
          診断・設定
        </NavLink>
        <NavLink to="/help" className="nav-link">
          ヘルプ
        </NavLink>
      </nav>
    </aside>
  );
}
