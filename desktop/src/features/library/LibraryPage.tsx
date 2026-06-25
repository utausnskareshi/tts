// 出力ライブラリ画面。生成済み音声の一覧・再生・お気に入り・再生成・削除。

import { useEffect, useRef, useState } from "react";
import { useNavigate } from "react-router-dom";

import { api, getBaseUrl, inTauri } from "../../api/client";
import type { LibraryItem } from "../../types";

export function LibraryPage() {
  const [items, setItems] = useState<LibraryItem[]>([]);
  const [base, setBase] = useState<string>("");
  const [query, setQuery] = useState("");
  const [error, setError] = useState<string | null>(null);
  const navigate = useNavigate();
  // reload の世代カウンタ。連続検索で遅い旧応答が新しい一覧を上書きするのを防ぐ(最新要求のみ反映)。
  const reloadGen = useRef(0);

  const reload = () => {
    const my = ++reloadGen.current;
    api
      .listLibrary(query ? { query } : undefined)
      .then((list) => {
        if (my !== reloadGen.current) return; // 後着の古い応答は破棄(入力欄と表示の食い違いを防ぐ)
        setItems(list);
        setError(null); // 取得成功時は過去のエラー表示を消す(復帰後も古いエラーが残るのを防ぐ)。
      })
      .catch((e) => {
        if (my !== reloadGen.current) return;
        setError(e instanceof Error ? e.message : String(e));
      });
  };

  useEffect(() => {
    void getBaseUrl().then(setBase);
    reload();
  }, []);

  const onDelete = async (item: LibraryItem) => {
    // 破壊的操作(音声ファイルごと削除され元に戻せない)。誤クリック防止のため確認する。
    if (!window.confirm(`「${truncate(item.text, 20)}」を削除します。元に戻せません。`)) return;
    try {
      await api.deleteLibraryItem(item.id);
      setError(null);
      reload();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    }
  };

  const onToggleFav = async (item: LibraryItem) => {
    try {
      // PATCH の戻り値(更新済み項目)で該当行だけ差し替える。全件再取得・全行再描画を避け、
      // ★/☆ 切替を即時反映する(favorite はテキスト検索 query の絞り込みに影響しない)。
      const updated = await api.updateLibraryItem(item.id, { favorite: !item.favorite });
      setItems((prev) => prev.map((it) => (it.id === updated.id ? updated : it)));
      setError(null);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    }
  };

  // 保存/ダウンロードの既定ファイル名 = 一覧左端のユニーク名称 ＋ 拡張子。
  const defaultFileName = (item: LibraryItem): string =>
    `${uniqueName(item)}.${item.audio_format || "wav"}`;

  const onSave = async (item: LibraryItem) => {
    const filename = defaultFileName(item);
    if (inTauri()) {
      // ネイティブの保存ダイアログで保存先を選び、バックエンドがその場所へコピーする。
      try {
        const { save } = await import("@tauri-apps/plugin-dialog");
        const path = await save({
          defaultPath: filename,
          filters: [{ name: "音声", extensions: [item.audio_format || "wav"] }],
        });
        if (!path) return; // キャンセル
        await api.saveLibraryItem(item.id, path);
        setError(null);
      } catch (e) {
        setError(e instanceof Error ? e.message : String(e));
      }
    } else {
      // ブラウザ(開発)フォールバック: 保存先選択は不可だがダウンロードはできる。
      const a = document.createElement("a");
      a.href = `${base}/library/${item.id}/audio`;
      a.download = filename;
      document.body.appendChild(a);
      a.click();
      a.remove();
    }
  };

  const onRegen = (item: LibraryItem) => {
    let params: Record<string, unknown> = {};
    try {
      params = JSON.parse(item.params_json) as Record<string, unknown>;
    } catch {
      params = {};
    }
    // DB の audio_format は型上 string のため、許可リストで想定外の値を弾く。
    // 未知のフォーマット値は undefined にして、EnginePage 側の "?? wav" フォールバックを機能させる。
    const fmt = (["wav", "mp3", "flac"] as const).find((f) => f === item.audio_format);
    // エンジン画面へテキスト・パラメータを引き継いで遷移する。
    navigate(`/engine/${item.engine_id}`, {
      state: {
        text: item.text,
        params,
        voiceId: item.voice_id ?? undefined,
        designPrompt: item.voice_design_prompt ?? undefined,
        referencePath: item.reference_audio_path ?? undefined,
        refTranscript: item.reference_transcript ?? undefined,
        language: item.language ?? undefined,
        // モーフィング・出力後処理も復元する(欠落すると同じ条件で再生成しても別音声になる)。
        morphTarget: item.morph_target_voice_id ?? undefined,
        morphRate: item.morph_rate ?? undefined,
        format: fmt,
        normalize: item.normalize_lufs != null ? true : undefined,
        trim: item.trim_silence ?? undefined,
        fadeMs: item.fade_out_ms ?? undefined,
      },
    });
  };

  return (
    <div className="page">
      <h1>出力ライブラリ</h1>
      <div className="row" style={{ marginTop: 12 }}>
        <input
          aria-label="テキストで検索"
          placeholder="テキストで検索"
          value={query}
          onChange={(e) => setQuery(e.target.value)}
          onKeyDown={(e) => {
            // Enter で検索する。ただし IME 変換確定中(isComposing)の Enter は無視する
            // (日本語入力の変換確定が誤って検索になるのを防ぐ)。
            if (e.key === "Enter" && !e.nativeEvent.isComposing) reload();
          }}
        />
        <button onClick={reload}>検索</button>
      </div>
      {error && <p className="error">{error}</p>}

      {items.length === 0 ? (
        <p className="muted" style={{ marginTop: 16 }}>
          まだ音声がありません。
        </p>
      ) : (
        <table className="table" style={{ marginTop: 16 }}>
          <thead>
            <tr>
              <th>名称</th>
              <th>テキスト</th>
              <th>エンジン</th>
              <th>長さ</th>
              <th>再生</th>
              <th>操作</th>
            </tr>
          </thead>
          <tbody>
            {items.map((it) => (
              <tr key={it.id}>
                <td>
                  <code className="small">{uniqueName(it)}</code>
                </td>
                <td title={it.text}>{truncate(it.text, 36)}</td>
                <td>{it.engine_id}</td>
                <td>{it.duration_sec.toFixed(1)}秒</td>
                <td>
                  {base && (
                    <audio
                      controls
                      preload="none"
                      src={`${base}/library/${it.id}/audio`}
                      aria-label={`${uniqueName(it)} の音声プレーヤー`}
                      style={{ height: 32 }}
                    />
                  )}
                </td>
                <td>
                  <div className="row">
                    <button
                      onClick={() => onToggleFav(it)}
                      aria-pressed={it.favorite}
                      aria-label={it.favorite ? "お気に入り解除" : "お気に入りに追加"}
                      title={it.favorite ? "お気に入り解除" : "お気に入りに追加"}
                    >
                      <span aria-hidden="true">{it.favorite ? "★" : "☆"}</span>
                    </button>
                    <button onClick={() => onSave(it)} title="フォルダを選んで保存">
                      保存
                    </button>
                    {/* バッチ(project)・編集(editor)・取り込み(import)は単一エンジン画面で
                        再生成できないため非表示。 */}
                    {!["project", "editor", "import"].includes(it.engine_id) && (
                      <button onClick={() => onRegen(it)}>再生成</button>
                    )}
                    <button onClick={() => onDelete(it)}>削除</button>
                  </div>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </div>
  );
}

function truncate(s: string, n: number): string {
  return s.length > n ? `${s.slice(0, n)}…` : s;
}

function pad2(n: number): string {
  return String(n).padStart(2, "0");
}

/** 出力ごとのユニークな名称(エンジン名＋生成日時 YYYYMMDD_HHMMSS、ローカル時刻)。
 *  一覧の左端表示と、保存/ダウンロードの既定ファイル名の双方に用いる。 */
function uniqueName(item: LibraryItem): string {
  const d = new Date(item.created_at);
  if (Number.isNaN(d.getTime())) {
    // created_at が解釈できない場合は数字のみ抽出、それも無ければ id でフォールバック。
    const digits = (item.created_at || "").replace(/\D/g, "").slice(0, 14);
    return `${item.engine_id}_${digits || item.id}`;
  }
  const stamp =
    `${d.getFullYear()}${pad2(d.getMonth() + 1)}${pad2(d.getDate())}` +
    `_${pad2(d.getHours())}${pad2(d.getMinutes())}${pad2(d.getSeconds())}`;
  return `${item.engine_id}_${stamp}`;
}
