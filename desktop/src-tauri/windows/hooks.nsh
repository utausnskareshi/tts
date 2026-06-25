; TTS Voice Studio 用 NSIS インストーラ/アンインストーラ フック。
;
; 目的:
;   1. インストール/アンインストール前に同梱バックエンド(tts-backend.exe)を確実に停止する。
;      強制終了/クラッシュで孤児化した tts-backend.exe が $INSTDIR\binaries\tts-backend.exe を
;      実行中ロックすると、上書き再インストールや削除が失敗するため、これを未然に解除する。
;   2. アンインストール後、ユーザー確認のうえ「アプリが追加したもの」を完全に削除する:
;      - データ($LOCALAPPDATA\TTSVoiceStudio: モデル・各エンジンのuv環境・生成音声・参照音声・設定DB)
;      - アプリ専用 WSL ディストロ(TTSVoiceStudio-Zonos2)
;      - このアプリが有効化した WSL2 機能(マーカーがある場合のみ。管理者UAC・要再起動)
;      git clone 型エンジン(Irodori)の .git は読み取り専用属性のため、削除前に属性を解除して
;      「一部ファイルを削除できない」状態を防ぐ(=完全削除を保証)。
;      サイレントアンインストール時は確認できないため、安全側で残置する。

!macro NSIS_HOOK_PREINSTALL
  ; 上書き再インストール時に、稼働中の旧バックエンドを停止してファイルロックを解除する
  ; (未起動なら no-op で無害)。/T で配下のワーカー(別venvのpython)も含めて停止する。
  nsExec::Exec 'taskkill /F /T /IM tts-backend.exe'
!macroend

!macro NSIS_HOOK_PREUNINSTALL
  ; アンインストール前にバックエンドを停止し、$INSTDIR\binaries\tts-backend.exe のロックを解除する。
  nsExec::Exec 'taskkill /F /T /IM tts-backend.exe'
!macroend

!macro NSIS_HOOK_POSTUNINSTALL
  ; ユーザーデータ等の削除を確認する。サイレント時(自動アンインストール)は確認不可のため残す。
  IfSilent tts_keep_data
  MessageBox MB_YESNO|MB_ICONQUESTION "ユーザーデータ(ダウンロード済みモデル・生成した音声・参照音声・設定)を削除しますか？$\n$\nアプリ専用の WSL ディストロ(TTSVoiceStudio-Zonos2)を削除し、このアプリが WSL2 を有効化していた場合は WSL2 機能の無効化(管理者の許可と PC の再起動が必要)も行います。アプリ導入前から WSL/Docker 等をお使いの場合は無効化しません。$\n$\n保存先: $LOCALAPPDATA\TTSVoiceStudio$\n$\n「いいえ」を選ぶとデータと WSL 設定は残ります(後で手動削除できます)。" IDNO tts_keep_data

  ; このアプリが WSL2 機能を有効化していたか(マーカーの有無)を、データ削除より前に確認する($0 に保持)。
  StrCpy $0 "0"
  IfFileExists "$LOCALAPPDATA\TTSVoiceStudio\wsl\.app_enabled_wsl2" 0 tts_after_marker
  StrCpy $0 "1"
  tts_after_marker:

  ; 専用ディストロを登録解除する(ext4.vhdx のロック解除。管理者不要)。
  nsExec::Exec 'wsl --unregister TTSVoiceStudio-Zonos2'

  ; このアプリが WSL2 を有効化していた場合のみ Windows 機能を無効化する(管理者UAC・要再起動)。
  ; 他用途(ユーザーが元々持つ WSL/Docker 等)を壊さないため、マーカーがある場合に限定する。
  ; インストーラは currentUser(非昇格)のため、runas 動詞で UAC 昇格して DISM を実行する。
  ; $1 は「無効化処理を起動できたか」のフラグ。既定は "0"(未実行)とし、起動成功時のみ "1" にする。
  StrCpy $1 "0"
  StrCmp $0 "1" 0 tts_skip_wsl_disable
  ; 起動可否(UAC 受諾・プロセス生成可否)は ExecShellWait のエラーフラグで判定する(ClearErrors→IfErrors)。
  ; ExecShellWait は ExecWait と異なり終了コード取得用の出力変数を受け付けない(渡すと makensis が
  ; コンパイルエラーになる)ため、戻り値引数は渡さない。
  ; 注意: 判定できるのは ShellExecuteEx の「起動可否」のみで DISM 自体の終了コードではない。さらに cmd の
  ; & 連結のため DISM の終了コードは厳密判定不可。よって UAC 拒否/起動失敗の検出に限り改善する。
  ClearErrors
  ExecShellWait "runas" "$SYSDIR\cmd.exe" '/c dism /online /disable-feature /featurename:Microsoft-Windows-Subsystem-Linux /norestart & dism /online /disable-feature /featurename:VirtualMachinePlatform /norestart' SW_HIDE
  ; エラーフラグが立っていれば起動自体に失敗(UAC 拒否を含む)。立っていなければ起動成功とみなす。
  IfErrors tts_wsl_disable_failed
  StrCpy $1 "1"
  tts_wsl_disable_failed:
  tts_skip_wsl_disable:

  ; 読み取り専用属性(git の .git/objects 等)を解除してから再帰削除する(完全削除を保証)。
  ; これをしないと Irodori 等の .git 配下が読み取り専用で残り、削除が一部失敗する。
  nsExec::Exec 'cmd /c attrib -r -s -h "$LOCALAPPDATA\TTSVoiceStudio\*" /s /d'
  RMDir /r "$LOCALAPPDATA\TTSVoiceStudio"

  ; 無効化を「対象($0=1)かつ起動成功($1=1)」のときのみ完了通知する。
  ; UAC 拒否/起動失敗($1=0)で誤って「無効化しました・要再起動」と通知する不具合を防ぐ。
  StrCmp $0 "1" 0 tts_keep_data
  StrCmp $1 "1" 0 tts_wsl_disable_not_run
  MessageBox MB_OK|MB_ICONINFORMATION "このアプリが有効化した WSL2 機能を無効化しました。完全に反映するには PC の再起動が必要です。"
  Goto tts_keep_data
  tts_wsl_disable_not_run:
  ; 起動できなかった場合(UAC 拒否等)は別文面で案内し、誤通知を避ける。
  MessageBox MB_OK|MB_ICONEXCLAMATION "WSL2 機能の無効化は実行されませんでした。必要なら管理者権限で手動で無効化してください。"

  tts_keep_data:
!macroend
