# TTS Voice Studio

完全オフラインで動作する、Windows 向けのローカル TTS（テキスト読み上げ）音声作成アプリです。複数の TTS エンジンを 1 つの画面から統一的に扱い、長文ナレーション・ボイスクローン・発音辞書・プロジェクト編集・音声ファイル編集などをまとめて行えます。

- **デスクトップアプリ**: [Tauri](https://tauri.app/) + React + TypeScript
- **バックエンド**: Python（FastAPI / uv）。各エンジンをオーケストレーションする
- **対象 OS**: Windows 10 / 11（64bit）
- **ライセンス**: MIT（[LICENSE](LICENSE)）

> クラウドや外部 API は使いません。音声生成はすべて手元の PC 上で完結します。

---

## ✨ 主な機能

- **4 エンジンを統一 UI で利用**（下記「対応エンジン」）。エンジンごとの能力に応じて画面が動的に構成されます。
- **長文ナレーション**: 長文を改行などで区切って分割生成し、無音を挟んで 1 本の音声に連結。全区間を同一話者に固定。
- **ボイスデザイン / ボイスクローン**: テキスト記述で声を作る、参照音声から声を複製する（同意ゲート付き）。作った声はボイスライブラリに保存して再利用可能。
- **発音辞書**: 単語の読みをユーザー辞書で上書き（全エンジン共通）。
- **プロジェクト / バッチ**: 小説などの長文を行単位でまとめて生成。
- **マルチ話者タイムライン + SRT 字幕**出力。
- **A/B 比較**、**音声ファイル編集**（トリム・連結・合成・BGM・効果音など、ffmpeg ベース）。
- **出力ライブラリ**（SQLite）でお気に入り・タグ・検索・保存・再生成。
- **初回ガイド**（ハードウェア検出 / WSL 案内）、**クレジット自動生成**。
- **VRAM 単一ロード制御**: GPU は同時に 1 エンジンのみロードし、メモリ枯渇を防止。

---

## 🔌 対応エンジン

エンジン本体・モデルはリポジトリには**同梱していません**。アプリ内の「ダウンロード管理」から実行時に取得・セットアップします（各配布元の規約・ライセンスに従います）。

| エンジン | 種別 | 言語 | GPU目安 | ライセンス | 備考 |
|---|---|---|---|---|---|
| [VOICEVOX](https://voicevox.hiroshiba.jp/) | ローカルHTTP | 日本語 | CPU可 | エンジン: LGPL 等 / キャラクター: 各規約 | **クレジット表記が必要**。アプリが自動取得・起動 |
| [Irodori-TTS](https://github.com/Aratako/Irodori-TTS) | Python ワーカー | 日本語 | 約4GB | コード: MIT（モデルは各モデルカード参照） | 48kHz、絵文字による感情制御・ボイスデザイン・クローン |
| [VoxCPM2](https://github.com/OpenBMB/VoxCPM) | Python ワーカー | 多言語(30) | 約8GB | Apache-2.0 | ボイスデザイン・Hi-Fi クローン・クロスリンガル |
| [ZONOS2](https://github.com/Zyphra/ZONOS2) | WSL2 ワーカー | 多言語(10) | 約16GB | Apache-2.0 | Linux 専用のため WSL2 上で動作（アプリが専用ディストロを自動構築） |

---

## 💻 動作要件

- Windows 10 / 11（64bit）
- **ffmpeg / ffprobe** が PATH に通っていること（音声の後処理・編集に使用。診断画面で確認できます）
- GPU を使うエンジンには対応 NVIDIA GPU と十分な VRAM（上表の目安）
- ZONOS2 を使う場合は **WSL2**（アプリが案内・自動セットアップ）
- ディスク空き容量（エンジン・モデルのダウンロードに数〜数十 GB）

---

## 📥 インストール（利用者向け）

1. [Releases](https://github.com/utausnskareshi/tts/releases) ページから最新の `TTS Voice Studio_<version>_x64-setup.exe` をダウンロードします。
2. インストーラを実行してインストールします。
3. アプリを起動し、初回ガイドに従って使いたいエンジンをダウンロード・セットアップします。

> インストーラは GitHub Actions（[`.github/workflows/release.yml`](.github/workflows/release.yml)）が、`v*` タグの push をトリガにビルドして Release に添付します。

---

## 🛠️ ソースからのビルド（開発者向け）

### 前提ツール

- [Node.js](https://nodejs.org/) 22 系 + [pnpm](https://pnpm.io/) 10 系
- [Rust](https://www.rust-lang.org/)（stable）
- [uv](https://docs.astral.sh/uv/)（Python 3.12 系。VoxCPM2 が Python < 3.13 を要求するため）

### 開発実行

```powershell
pnpm -C desktop install
pnpm -C desktop tauri dev
```

### インストーラのビルド

```powershell
# 1) バックエンドを単一 exe 化し、Tauri の同梱先へ配置
pwsh scripts/build-backend.ps1

# 2) フロントエンド + Tauri をビルド（NSIS インストーラを生成）
pnpm -C desktop tauri build
```

生成物: `desktop/src-tauri/target/release/bundle/nsis/TTS Voice Studio_<version>_x64-setup.exe`

### リリース手順

バージョン定義（`tauri.conf.json` / `package.json` / `Cargo.toml` / `pyproject.toml` / `main.py` の `APP_VERSION`）を更新し、対応するタグを push すると CI が自動でインストーラをビルドして Release を作成します。

```powershell
git tag v1.0.0
git push origin v1.0.0
```

---

## 📁 リポジトリ構成

```
backend/    Python バックエンド（FastAPI / uv）。エンジンのオーケストレーション
desktop/    Tauri + React + TypeScript デスクトップアプリ
scripts/    ビルド補助スクリプト
.github/    GitHub Actions（リリースワークフロー）
```

---

## 🙏 クレジット / サードパーティ

本アプリは以下の TTS エンジン・OSS を利用しています（実行時に各配布元から取得）。各ソフトウェアの著作権・ライセンス・利用規約は各配布元に帰属します。

- **VOICEVOX** — © VOICEVOX / 各キャラクター提供者。**利用音声にはクレジット表記が必要です**（アプリのクレジット自動生成機能を利用してください）。
- **Irodori-TTS** — © Aratako ほか
- **VoxCPM2** — © OpenBMB
- **ZONOS2** — © Zyphra
- **Tauri** / **React** / **Vite** ほか各 OSS

各エンジンのモデル重みは、それぞれのモデルカードに記載のライセンス・利用条件に従って利用してください。

---

## 📄 ライセンス

本リポジトリのコードは [MIT License](LICENSE) で配布します。
ただし、本アプリが実行時に取得・利用する各 TTS エンジンおよびモデルは、それぞれのライセンス・利用規約に従います（上記クレジット参照）。
