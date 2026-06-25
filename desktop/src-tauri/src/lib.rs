// TTS Voice Studio デスクトップシェル(Tauri)。
//
// 役割:
//   1. Python バックエンド(FastAPI)を子プロセスとして起動・監視する。
//      - 本番(インストーラ配布): 同梱した tts-backend.exe を起動する。
//      - 開発: ソースツリーの backend を `uv run` で起動する。
//   2. アプリ終了時にバックエンドプロセスを(子孫ごと)確実に停止する。
//   3. フロントエンドへバックエンドのベースURLを提供する。

use std::path::PathBuf;
use std::process::{Child, Command, Stdio};
use std::sync::Mutex;

#[cfg(windows)]
use std::os::windows::io::AsRawHandle;
#[cfg(windows)]
use std::os::windows::process::CommandExt;

use tauri::{Manager, RunEvent};
use tauri_plugin_dialog::{DialogExt, MessageDialogKind};

/// バックエンドが listen するローカルポート。
/// `tts_backend.config.Settings` の既定値(8769)と一致させる。
const BACKEND_PORT: u16 = 8769;

/// 起動した Python バックエンドの子プロセスを保持する状態。
struct BackendProcess(Mutex<Option<Child>>);

/// 開発時に参照する backend ディレクトリ(コンパイル時のソースツリー基準)。
fn backend_dir() -> PathBuf {
    let manifest_dir = env!("CARGO_MANIFEST_DIR");
    PathBuf::from(manifest_dir)
        .join("..")
        .join("..")
        .join("backend")
}

/// バックエンドの stdout/stderr を data_dir/backend.log へ追記する Stdio ペアを返す。
/// 配布版(同梱exe)はコンソールが無く CREATE_NO_WINDOW のため出力が失われ、起動失敗や
/// 生成中クラッシュの原因を追跡できない。backend の既定 data_dir(%LOCALAPPDATA%\TTSVoiceStudio)
/// へ明示的にログ化する。開けない場合は null にフォールバックし起動自体は妨げない。
fn backend_log_stdio() -> (Stdio, Stdio) {
    if let Some(local) = std::env::var_os("LOCALAPPDATA") {
        let dir = PathBuf::from(local).join("TTSVoiceStudio");
        let _ = std::fs::create_dir_all(&dir);
        let log_path = dir.join("backend.log");

        // 肥大化防止のため閾値超過時のみ .old へ退避する簡易1世代ローテーション。
        // append のみで上限が無いと backend.log が無制限に肥大化するため、open 直前に
        // 現在サイズを確認し、5MiB を超えていれば backend.log.old へリネームして開き直す。
        // metadata 取得失敗(初回でファイル未存在)はサイズ 0 扱いで通常オープンへ進む。
        // rename 失敗は既存の null フォールバック方針と同じ最善努力として無視し、起動を妨げない。
        const MAX_LOG_BYTES: u64 = 5 * 1024 * 1024;
        let size = std::fs::metadata(&log_path).map(|m| m.len()).unwrap_or(0);
        if size > MAX_LOG_BYTES {
            let _ = std::fs::rename(&log_path, dir.join("backend.log.old"));
        }

        if let Ok(file) = std::fs::OpenOptions::new()
            .create(true)
            .append(true)
            .open(&log_path)
        {
            if let Ok(clone) = file.try_clone() {
                return (Stdio::from(file), Stdio::from(clone));
            }
        }
    }
    (Stdio::null(), Stdio::null())
}

/// 致命的エラー時に Windows が表示するシステムダイアログ
/// (「<exe名> - アプリケーションエラー」やハードエラー)を抑止する。
/// このエラーモードは子プロセスへ継承されるため、アプリ終了時などに起動する補助プロセス
/// (taskkill 等)が、OS のセッション破棄中の初期化失敗でダイアログを出すのを防ぐ(多層防御)。
/// プロセス開始直後に一度だけ呼ぶ。
#[cfg(windows)]
fn suppress_error_dialogs() {
    use windows_sys::Win32::System::Diagnostics::Debug::{
        SetErrorMode, SEM_FAILCRITICALERRORS, SEM_NOGPFAULTERRORBOX, SEM_NOOPENFILEERRORBOX,
    };
    unsafe {
        // 既存モードを保持したまま OR で追加する(SetErrorMode は前回値を返す)。
        let prev = SetErrorMode(0);
        SetErrorMode(prev | SEM_FAILCRITICALERRORS | SEM_NOGPFAULTERRORBOX | SEM_NOOPENFILEERRORBOX);
    }
}

/// バックエンドの子プロセスを「ジョブ閉鎖時に子孫ごと強制終了する」ジョブへ割り当てる。
/// 本アプリ(Tauri)プロセスの終了時(通常終了・OS シャットダウンによる強制終了のいずれでも)に、
/// OS がバックエンドとその子孫(エンジンワーカー等)をまとめて回収する。
/// 従来は終了時に `taskkill /T` を起動していたが、OS のセッション破棄中に taskkill.exe の起動が
/// 失敗し「taskkill.exe」エラーダイアログが出る原因になっていた。ジョブ方式は別プロセスを
/// 起動しないため、この問題が原理的に起きない。割り当ては最善努力(失敗してもバックエンド起動は
/// 妨げない)。ジョブハンドルは意図的に閉じず、プロセス終了時に OS が閉じることで kill-on-close を
/// 発火させる(これがツリー回収の本体)。
#[cfg(windows)]
fn assign_kill_on_close_job(child: &Child) {
    use windows_sys::Win32::System::JobObjects::{
        AssignProcessToJobObject, CreateJobObjectW, JobObjectExtendedLimitInformation,
        SetInformationJobObject, JOBOBJECT_EXTENDED_LIMIT_INFORMATION,
        JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE,
    };
    unsafe {
        let job = CreateJobObjectW(std::ptr::null(), std::ptr::null());
        if job.is_null() {
            return;
        }
        let mut info: JOBOBJECT_EXTENDED_LIMIT_INFORMATION = std::mem::zeroed();
        info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
        if SetInformationJobObject(
            job,
            JobObjectExtendedLimitInformation,
            &info as *const _ as *const core::ffi::c_void,
            std::mem::size_of::<JOBOBJECT_EXTENDED_LIMIT_INFORMATION>() as u32,
        ) == 0
        {
            return;
        }
        // child.as_raw_handle() は *mut c_void で windows-sys の HANDLE と同型。
        AssignProcessToJobObject(job, child.as_raw_handle() as _);
        // job ハンドルは閉じない(プロセス終了まで開いたままにして kill-on-close を効かせる)。
    }
}

/// Python バックエンドを起動する。
fn spawn_backend(app: &tauri::App) -> std::io::Result<Child> {
    // 本番(リリースビルド)のみ: 同梱されたバックエンドexe(リソース)を優先して起動する。
    // 開発(デバッグビルド)では、リソースとして配置されるのは codegen を通すための
    // プレースホルダ(空exe)である可能性があるため、必ずソースツリーを uv で起動する。
    if !cfg!(debug_assertions) {
        if let Ok(resource_dir) = app.path().resource_dir() {
            let bundled = resource_dir.join("binaries").join("tts-backend.exe");
            if bundled.exists() {
                // 前回セッションが強制終了/クラッシュした際に残った孤児バックエンドを掃除する。
                // (Windows は親終了時に子を自動回収しないため、ポート 8769 占有や VRAM 解放漏れが
                //  起きうる。未起動なら no-op で無害。本処理は同梱exe を起動する本番経路のみ。)
                #[cfg(windows)]
                {
                    let _ = Command::new("taskkill")
                        .args(["/F", "/T", "/IM", "tts-backend.exe"])
                        .creation_flags(0x0800_0000) // CREATE_NO_WINDOW
                        .status();
                }
                let mut cmd = Command::new(bundled);
                cmd.env("TTS_PORT", BACKEND_PORT.to_string());
                // stdout/stderr を backend.log に保存(クラッシュ・起動失敗の原因追跡用)。
                let (out, err) = backend_log_stdio();
                cmd.stdout(out).stderr(err);
                // コンソールサブシステムの exe を GUI から起動する際の黒窓を抑止する。
                #[cfg(windows)]
                cmd.creation_flags(0x0800_0000); // CREATE_NO_WINDOW
                let child = cmd.spawn()?;
                // 終了時のツリー回収をジョブへ委譲する(taskkill ダイアログ回避。割当は最善努力)。
                #[cfg(windows)]
                assign_kill_on_close_job(&child);
                return Ok(child);
            }
        }
    }
    // 開発: ソースツリーの backend を uv で起動する。
    let mut cmd = Command::new("uv");
    cmd.args(["run", "tts-backend"])
        .current_dir(backend_dir())
        .env("TTS_PORT", BACKEND_PORT.to_string());
    let (out, err) = backend_log_stdio();
    cmd.stdout(out).stderr(err);
    #[cfg(windows)]
    cmd.creation_flags(0x0800_0000); // CREATE_NO_WINDOW
    let child = cmd.spawn()?;
    #[cfg(windows)]
    assign_kill_on_close_job(&child);
    Ok(child)
}

/// バックエンドプロセスを停止する。
///
/// 子孫(エンジンワーカー等)を含むツリーの回収は、spawn 時に割り当てた kill-on-close
/// ジョブが担う(本アプリ終了時に OS がジョブを閉じ、まとめて強制終了する)。
/// 以前はここで `taskkill /F /T /PID` を起動していたが、OS のシャットダウンによる
/// セッション破棄中に taskkill.exe の初期化が失敗し、「taskkill.exe」エラーダイアログが
/// 表示される原因になっていた。別プロセスを起動しない child.kill() のみに変更し、ツリー回収は
/// ジョブへ委譲することで、このダイアログを原理的に発生させない。
fn stop_backend(child: &mut Child) {
    let _ = child.kill();
    let _ = child.wait();
}

/// フロントエンドが API 呼び出しに用いるベースURLを返す。
#[tauri::command]
fn backend_base_url() -> String {
    format!("http://127.0.0.1:{BACKEND_PORT}")
}

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
    // 致命的エラー時のシステムダイアログを抑止する(子プロセスへ継承され、終了時に起動する
    // 補助プロセスの初期化失敗で「<exe>.exe」エラーダイアログが出るのを防ぐ。多層防御)。
    #[cfg(windows)]
    suppress_error_dialogs();
    tauri::Builder::default()
        .plugin(tauri_plugin_opener::init())
        .plugin(tauri_plugin_dialog::init())
        .setup(|app| {
            // 同梱バックエンドの起動を数回リトライしてから最終判定する。
            // Windows 11 の「サインイン時にアプリを再起動」が有効だと、OS 再起動の直後に
            // (再起動前に起動していた)本アプリが自動で再起動される。その早期タイミングでは
            // ウイルス対策の実行ファイルスキャンや一時展開先(PyInstaller の _MEI)の準備中などの
            // 一過性要因で exe の spawn が失敗しうる。1回の失敗で「再インストール」ダイアログを
            // 出すと、実際は健全な環境でも誤って操作不能化する(WSL2 セットアップ後の再起動で
            // 実際に発生)。短い間隔で再試行し、全試行が失敗したときのみ恒久的失敗とみなす。
            const MAX_ATTEMPTS: u32 = 5;
            let mut last_err: Option<std::io::Error> = None;
            let mut started = false;
            for attempt in 1..=MAX_ATTEMPTS {
                match spawn_backend(app) {
                    Ok(child) => {
                        app.manage(BackendProcess(Mutex::new(Some(child))));
                        started = true;
                        break;
                    }
                    Err(err) => {
                        eprintln!(
                            "バックエンド起動に失敗しました(試行 {attempt}/{MAX_ATTEMPTS}): {err}"
                        );
                        last_err = Some(err);
                        // 次の試行まで少し待つ(一過性要因の解消を待つ)。最終試行後は待たない。
                        if attempt < MAX_ATTEMPTS {
                            std::thread::sleep(std::time::Duration::from_millis(1500));
                        }
                    }
                }
            }
            if !started {
                // release ビルドは windows_subsystem="windows" でコンソールが無く eprintln! の
                // 出力先が存在しないため、失敗が完全に握りつぶされる。ダイアログで明示する
                // (全試行失敗=主にインストール破損・uv 不在・exe 欠落など恒久的要因)。
                let detail = last_err
                    .map(|e| e.to_string())
                    .unwrap_or_else(|| "不明なエラー".to_string());
                eprintln!("バックエンドの起動に失敗しました(全 {MAX_ATTEMPTS} 回): {detail}");
                app.dialog()
                    .message(format!(
                        "バックエンドの起動に失敗しました。アプリを再インストールしてください。\n詳細: {detail}"
                    ))
                    .kind(MessageDialogKind::Error)
                    .title("TTS Voice Studio")
                    .blocking_show();
                // バックエンド不在では全API呼び出しが connection refused となり操作不能な
                // 「壊れたアプリ」になる。ダイアログの『再インストール』案内と挙動を一致させ、
                // アプリを終了する。なお Tauri はユーザ setup より前にメインウィンドウを生成
                // (config の visible 既定 true)し、exit(1) は即時でなく次のループ反復で処理されるため、
                // ダイアログ背後に空ウィンドウが一瞬見え、ダイアログを閉じた後に終了する。
                app.handle().exit(1);
            }
            Ok(())
        })
        .invoke_handler(tauri::generate_handler![backend_base_url])
        .build(tauri::generate_context!())
        .expect("Tauri アプリの初期化に失敗しました")
        .run(|app_handle, event| {
            if let RunEvent::Exit = event {
                if let Some(state) = app_handle.try_state::<BackendProcess>() {
                    if let Ok(mut guard) = state.0.lock() {
                        if let Some(mut child) = guard.take() {
                            stop_backend(&mut child);
                        }
                    }
                }
            }
        });
}
