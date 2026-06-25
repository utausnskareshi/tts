// アプリのルーティング。Tauri/ブラウザ双方で安定する HashRouter を用いる。

import { HashRouter, Navigate, Route, Routes, useParams } from "react-router-dom";

import { Layout } from "./components/Layout";
import { useEngineStore } from "./store/engines";
import { AudioEditPage } from "./features/audioedit/AudioEditPage";
import { ComparePage } from "./features/compare/ComparePage";
import { ProjectPage } from "./features/project/ProjectPage";
import { DiagnosticsPage } from "./features/diagnostics/DiagnosticsPage";
import { DictionaryPage } from "./features/dictionary/DictionaryPage";
import { DownloadsPage } from "./features/downloads/DownloadsPage";
import { EnginePage } from "./features/engine/EnginePage";
import { HelpPage } from "./features/help/HelpPage";
import { HomePage } from "./features/home/HomePage";
import { LibraryPage } from "./features/library/LibraryPage";
import { NarrationPage } from "./features/narration/NarrationPage";
import { VoiceLibraryPage } from "./features/voicelib/VoiceLibraryPage";
import { WizardPage } from "./features/wizard/WizardPage";
import "./styles.css";

// エンジンIDをキーにして EnginePage を再マウントし、エンジン切替時に
// 前エンジンの状態(話者ID・パラメータ等)が残らないようにする。
function EngineRoute() {
  const { engineId } = useParams();
  const activeId = useEngineStore((s) => s.activeId);
  const activating = useEngineStore((s) => s.activating);
  // 『起動中エンジン以外は表示しない』を強制する。起動中(または起動処理中)のエンジン画面だけを
  // 表示し、それ以外(サイドバーのロックをすり抜けた直接URL遷移・古いリンク等)はホームへ戻す。
  if (engineId !== activeId && engineId !== activating) {
    return <Navigate to="/" replace />;
  }
  return <EnginePage key={engineId} />;
}

export default function App() {
  return (
    <HashRouter>
      <Layout>
        <Routes>
          <Route path="/" element={<HomePage />} />
          <Route path="/engine/:engineId" element={<EngineRoute />} />
          <Route path="/library" element={<LibraryPage />} />
          <Route path="/voice-library" element={<VoiceLibraryPage />} />
          <Route path="/project" element={<ProjectPage />} />
          <Route path="/narration" element={<NarrationPage />} />
          <Route path="/compare" element={<ComparePage />} />
          <Route path="/audio-edit" element={<AudioEditPage />} />
          <Route path="/downloads" element={<DownloadsPage />} />
          <Route path="/dictionary" element={<DictionaryPage />} />
          <Route path="/wizard" element={<WizardPage />} />
          <Route path="/diagnostics" element={<DiagnosticsPage />} />
          <Route path="/help" element={<HelpPage />} />
          <Route path="*" element={<Navigate to="/" replace />} />
        </Routes>
      </Layout>
    </HashRouter>
  );
}
