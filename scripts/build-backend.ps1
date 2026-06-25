# バックエンドを単一exe(tts-backend.exe)にビルドし、Tauri の同梱先へ配置する。
# 使い方: PowerShell で  pwsh scripts/build-backend.ps1
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot

Push-Location (Join-Path $root "backend")
try {
    uv run --with pyinstaller pyinstaller --onefile --name tts-backend `
        --collect-submodules tts_backend `
        --collect-submodules uvicorn `
        --collect-submodules huggingface_hub `
        --hidden-import pynvml `
        --add-data "src/tts_backend/manifests;tts_backend/manifests" `
        --add-data "src/tts_backend/workers;tts_backend/workers" `
        --noconfirm run_backend.py
}
finally {
    Pop-Location
}

$binaries = Join-Path $root "desktop/src-tauri/binaries"
New-Item -ItemType Directory -Force $binaries | Out-Null
Copy-Item (Join-Path $root "backend/dist/tts-backend.exe") (Join-Path $binaries "tts-backend.exe") -Force
Write-Output "バックエンドexeをビルドし配置しました: $binaries\tts-backend.exe"
