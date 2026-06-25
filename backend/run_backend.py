"""PyInstaller 用エントリポイント。

配布版では、このスクリプトを PyInstaller で単一実行ファイル(tts-backend.exe)に
ビルドし、デスクトップアプリ(Tauri)に同梱して起動する。
"""

from tts_backend.main import main

if __name__ == "__main__":
    main()
