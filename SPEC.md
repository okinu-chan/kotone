# KOTONE 仕様書（SPEC）

この文書は、KOTONE をまったく知らない人（別の AI アシスタントを含む）が、
**いまのコードが何をしているか**を把握できるようにまとめたものです。

- **書いてあるのは、リポジトリ内のコード・設定ファイルで確認できたことだけです。**
  コード以外を根拠にした記述は、そのことを明記しています（7.4 節）。
- 要件（こうしたい）は [docs/requirements.md](docs/requirements.md) にあります。
  要件とコードが食い違う場合は、この文書がコードの実態を表します。
- [docs/design-notes.md](docs/design-notes.md) には古くなった記述が含まれます（7.5 節）。
- 確認した時点: 2026-09-25（この文書を追加したコミット）
- リポジトリ: <https://github.com/okinu-chan/kotone>（公開、MIT License）
- **更新の決まり:** コードを変えたら、同じコミットで SPEC.md と
  [CHANGELOG.md](CHANGELOG.md) も更新します。

---

## 目次

1. [目的](#1-目的)
2. [想定ハードウェア・OS](#2-想定ハードウェアos)
3. [全体構成](#3-全体構成)
4. [機能一覧と操作方法](#4-機能一覧と操作方法)
5. [設定項目](#5-設定項目)
6. [インストール・起動・更新](#6-インストール起動更新)
7. [既知の不具合と未実装の機能](#7-既知の不具合と未実装の機能)
8. [設計判断とその理由](#8-設計判断とその理由)

---

## 1. 目的

Raspberry Pi 上で動く、日本語ネイティブの音楽プレイヤーです。PC・スマートフォン・
タブレットのブラウザから操作します。目標は Sony NW-ZX300 のような軽快な操作感です
（`README.md`、`docs/requirements.md` 1.2）。

- 再生エンジンは MPD（Music Player Daemon）です。KOTONE は MPD を制御する
  バックエンドと、ブラウザで動く画面（SPA）で構成されます。
- 日本語の曲名・アーティスト名を、読み仮名にもとづく五十音順で並べます。
- 家庭内 LAN での利用が前提で、**認証の仕組みはありません**（`main.py` に認証の
  処理は無く、`docs/install.md` にも外部公開しないよう書かれています）。
- 名称は **KOTONE** です（2026-09-25 に確定）。パッケージ名・コマンド名・パス・
  サービス用ユーザー名・URL などの識別子には、小文字の `kotone` を使います
  （`kotone/__init__.py`）。

## 2. 想定ハードウェア・OS

### 2.1 インストーラが前提とするもの（`install.sh`）

| 項目 | 内容 |
|---|---|
| OS | Debian 系（`apt-get` が無ければ中止）。想定は公式 Raspberry Pi OS（Lite） |
| アーキテクチャ | `arm64` / `armhf` / `amd64`。それ以外は警告だけ出して続行 |
| Python | 3.11 以上（未満なら中止） |
| 音の出口 | USB DAC（ALSA）または Bluetooth（bluez-alsa 経由の A2DP） |
| 音楽の置き場所 | 任意のディレクトリ（`--music-dir`。既定は `/var/lib/kotone/music`） |

### 2.2 開発・動作確認に使っている実機

以下は Pi 上のコマンド出力で確認した構成です（コードの外の情報）。

| 項目 | 内容 |
|---|---|
| 本体 | Raspberry Pi 4B |
| OS | Debian GNU/Linux 13 (trixie)、aarch64 |
| ソフトウェア | Python 3.13.5、MPD 0.24.4、bluez-alsa 4.3.1 |
| 音楽用ドライブ | USB 接続の SSD（ext4、`/mnt/music` にマウント） |
| USB DAC | Topping E50 II |
| Bluetooth 機器 | JBL Tour Pro 3、Technics EAH-AZ100、Sony NW-ZX300（Bluetooth 受信）、Amazon Echo Dot |
| 操作端末 | Windows PC のブラウザ、iPhone 15 Pro の Safari |

---

## 3. 全体構成

### 3.1 プロセスと音の経路

```
ブラウザ（Svelte の SPA）
   │  REST（/api/...）+ WebSocket（/api/ws）
   ▼
kotone-backend（Python / FastAPI / uvicorn。ポート 8088、ワーカー 1）
   │  MPD プロトコル（localhost:6600）      ├─ SQLite（/var/lib/kotone/library.sqlite3）
   ▼                                         ├─ D-Bus（BlueZ・bluez-alsa の操作）
MPD                                          └─ rsgain / ffmpeg（ラウドネス計測・画像抽出）
   ├─ 出力「USB DAC」      → ALSA → USB DAC（ビットパーフェクト。DSD はネイティブ / DoP）
   ├─ 出力「USB DAC (PCM)」→ ALSA → 同じ USB DAC（DSD を PCM に変換して送る）
   └─ 出力「Bluetooth」    → ALSA（bluealsa）→ BlueZ → BT 機器
```

常駐するもの（systemd）:

| ユニット | 役割 | 定義 |
|---|---|---|
| `kotone.service` | バックエンド本体。ユーザー `kotone` で動く | `systemd/kotone.service` |
| `mpd.service` | 再生エンジン | Debian のパッケージ |
| `bluealsa.service` | Bluetooth の音声を ALSA に見せる。KOTONE 用の起動オプションを上書きする | `install.sh` が drop-in を書く |
| `kotone-storage-recover.timer` | 音楽用ドライブの見回り（2 分おき）。root で動く | `systemd/kotone-storage-recover.timer` |
| `kotone-storage-recover@.service` | 音楽用ドライブの自動復旧（udev とタイマーから起動） | `systemd/kotone-storage-recover@.service` |
| `kotone-bluetooth-recover.timer` | Bluetooth チップの見回り（1 分おき）。root で動く | `systemd/kotone-bluetooth-recover.timer` |
| `kotone-bluetooth-recover.service` | Bluetooth チップの自動復旧（タイマーから起動） | `systemd/kotone-bluetooth-recover.service` |

`kotone.service` の主な指定: `Restart=on-failure`、`Nice=5`、`LimitNOFILE=8192`、
`ProtectSystem=strict`（書き込みはデータ領域だけ許可）、`NoNewPrivileges=true`。

### 3.2 使用言語・ライブラリ

**バックエンド**（`backend/pyproject.toml`、Python 3.11 以上）

| ライブラリ | 用途 |
|---|---|
| FastAPI / uvicorn[standard] | REST・WebSocket の API |
| python-multipart | m3u インポートのファイル受け取り |
| python-mpd2 | MPD との通信（asyncio 版） |
| mutagen | タグの読み取り |
| Pillow | アートワークの縮小・PNG 化 |
| pydantic / pydantic-settings | 入力検証・環境設定の読み込み |
| fugashi / unidic-lite | 形態素解析による読み仮名の生成 |
| dbus-fast | BlueZ・bluez-alsa の D-Bus 操作 |

開発用: pytest、pytest-asyncio、httpx、ruff（1 行 100 文字）。

**フロントエンド**（`frontend/package.json`）: Svelte 5（runes）と Vite 6 です。
ビルド済みの `frontend/dist/` をリポジトリに含めるので、**Pi 上でのビルドは不要**です。

**外部コマンド**（`install.sh` が apt で入れるもの）: `mpd`、`mpc`、`ffmpeg`、
`alsa-utils`、`bluez`、`bluez-alsa-utils`、`rfkill`、`git` ほか。
`rsgain` は apt にあれば入れます（無い環境では `--with-rsgain` 指定時だけ GitHub から取得）。

**データベース**: SQLite（WAL モード。`kotone/db/database.py`）。

### 3.3 ディレクトリ構成

```
.
├── backend/                 バックエンド（Python パッケージ kotone）
│   ├── kotone/
│   │   ├── __main__.py      kotone-backend（uvicorn の起動）
│   │   ├── main.py          FastAPI アプリの組み立て・フロントエンドの配信
│   │   ├── context.py       共有オブジェクト（AppContext）とスキャン管理（ScanManager）
│   │   ├── config.py        デプロイ設定（環境変数 KOTONE_*）
│   │   ├── settings.py      利用者設定（SQLite に保存。画面から変更）
│   │   ├── playback.py      再生制御（スコープ・リピート・ランダム・音量・ラウドネス補正）
│   │   ├── mpdclient.py     MPD 接続（再接続・idle 購読）
│   │   ├── outputs.py       出力先（USB DAC / Bluetooth）の切り替え、DSD の出力方式、ALSA の hw_params
│   │   ├── bluetooth.py     Bluetooth 機器の管理（BlueZ / bluez-alsa を D-Bus で操作）
│   │   ├── storage.py       音楽用ドライブの見張り
│   │   ├── repository.py    ライブラリの検索・並べ替えクエリ
│   │   ├── playlists.py     プレイリスト（m3u の入出力を含む）
│   │   ├── editing.py       タグ・読み仮名の手動修正（DB のみ）
│   │   ├── stats.py         実測値の記録（計測速度・「最近追加」の起点）
│   │   ├── events.py        WebSocket へ流すイベントバス
│   │   ├── cli.py           kotone-cli
│   │   ├── api/             REST / WebSocket のルーター
│   │   ├── db/              SQLite 接続とマイグレーション（migrations/NNNN_*.sql）
│   │   ├── library/         スキャン・タグ・アーティスト分割・アートワーク・ラウドネス計測
│   │   └── text/            読み仮名の生成・ソートキーと頭文字
│   ├── tests/               pytest
│   └── pyproject.toml
├── frontend/                Web UI（Svelte 5 + Vite）
│   ├── src/                 App.svelte、lib/（api・ストア・ルーター・components/）
│   └── dist/                ビルド済みファイル（リポジトリに含める）
├── config/
│   ├── mpd.conf.template    install.sh が /etc/mpd.conf に展開する
│   └── 99-kotone-storage.rules   udev ルール（ドライブの再接続で自動復旧を起動）
├── systemd/                 kotone.service、ドライブ自動復旧のサービスとタイマー
├── scripts/
│   ├── kotone-update        更新コマンド（/usr/local/bin に入る）
│   ├── kotone-cli-wrapper   kotone-cli のラッパー（/usr/local/bin/kotone-cli）
│   ├── kotone-storage-recover   ドライブの自動復旧（/usr/local/sbin に入る）
│   └── kotone-bluetooth-recover Bluetooth チップの自動復旧（/usr/local/sbin に入る）
├── docs/                    要件定義書・設計メモ・インストール手順・アートワーク推奨仕様
├── install.sh / uninstall.sh
├── SPEC.md / CHANGELOG.md / README.md / LICENSE（MIT）
```

**インストール後の配置**（`install.sh`）

| パス | 内容 | 更新時 |
|---|---|---|
| `/opt/kotone` | アプリ本体（git 管理） | `kotone-update` で更新 |
| `/opt/kotone/backend/.venv` | Python 仮想環境 | `kotone-update` で更新 |
| `/var/lib/kotone/library.sqlite3` | タグ DB・プレイリスト・設定 | 保持 |
| `/var/lib/kotone/artwork/` | アートワークのキャッシュ | 保持 |
| `/var/lib/kotone/backups/` | DB のバックアップ（10 世代まで。`cli.py`） | 保持 |
| `/var/lib/kotone/mpd/` | MPD のデータベース・状態 | 保持 |
| `/etc/kotone/kotone.env` | デプロイ設定（3.6 節） | 保持 |
| `/etc/mpd.conf` | MPD の設定（元の設定は `/etc/mpd.conf.kotone-backup`） | 保持 |
| `/run/kotone-storage/status.json` | 自動復旧の状態（root が書き、KOTONE が読む） | 再起動で消える |

**注意:** pip は `kotone` パッケージを仮想環境の `site-packages` に**コピー**します。
`/opt/kotone/backend/kotone/` を書き換えただけでは動作は変わりません
（`kotone-update` は `pip install` し直すので問題ありません）。

### 3.4 データベース

マイグレーションは `backend/kotone/db/migrations/NNNN_*.sql` を番号順に適用します。
適用済みの番号は `schema_version` テーブルに残り、未適用の分だけが走ります。
**前方向だけで、巻き戻しはありません**（`kotone/db/migrations.py`）。
既定では、バックエンドの起動時に自動で適用されます（`auto_migrate`）。

| 番号 | 内容 |
|---|---|
| 0001 | 初期スキーマ |
| 0002 | 実測値の記録（`runtime_stats`） |
| 0003 | 頭文字を五十音の 1 文字単位へ詰め直す |
| 0004 | クロスフェード設定の削除 |
| 0005 | 「最近追加」の起点 |
| 0006 | プレイリストの並び順 |
| 0007 | フォルダ画像の署名（`artwork.folder_sig`） |

テーブル: `artists`、`genres`、`albums`、`tracks`、`track_artists`（曲とアーティストの
多対多）、`album_artists`、`track_genres`、`artwork`、`artwork_files`、`playlists`、
`playlist_tracks`、`settings`、`scan_state`、`player_state`、`runtime_stats`。

DB への接続はスレッドごとに 1 本です。スレッドが終わると、その接続を閉じます
（`kotone/db/database.py`）。

### 3.5 API

すべて `/api` の下にあります。API ドキュメント（Swagger UI）は `/api/docs` です。

| 分類 | エンドポイント |
|---|---|
| 再生 | `GET /player`、`POST /player/{play,pause,toggle,stop,next,previous,seek,volume}`、`POST /player/scope`（範囲を読み込んで再生）、`POST /player/tracks`（曲リストを再生）、`POST /player/repeat/{off,one,range}`、`POST /player/order/{normal,shuffle,random}`、`GET /player/queue` |
| ライブラリ | `GET /library/{stats,sorts,albums,formats,artists,tracks,genres,years,search}`、`GET /library/albums/{id}`、`/artists/{id}`、`/tracks/{id}`、`GET /library/initials/{albums,artists,tracks}` |
| アートワーク | `GET /artwork/{album_id}`（`?tier=small|medium|large`、既定 `medium`）、`GET /artwork/{album_id}/info` |
| プレイリスト | `GET/POST /playlists`、`POST /playlists/reorder`、`GET/PATCH/DELETE /playlists/{id}`、`POST /playlists/{id}/{tracks,remove,move,reorder}`、`GET /playlists/{id}/export`、`POST /playlists/import` |
| 編集 | `PATCH /edit/{artists,albums,tracks}/{id}`、`POST /edit/artists/merge`、`POST /edit/reading/suggest`、`POST /edit/tracks/{id}/unlock`、`POST /edit/{table}/{id}/unlock-reading` |
| 出力・Bluetooth | `GET /outputs`、`POST /outputs/select`、`GET /bluetooth`、`POST /bluetooth/{power,scan,pair,connect,disconnect,forget}`、`GET /bluetooth/codec` |
| 設定・システム | `GET/PATCH /settings`、`GET /storage`、`GET/POST /scan`、`GET/POST /scan/loudness`、`POST /scan/loudness/calibrate`、`GET /scan/analyze-artists`、`GET /system`、`GET /health` |
| WebSocket | `/api/ws` |

**WebSocket**（`kotone/api/ws.py`）: 接続直後に、再生状態（`player`）・スキャン状態
（`scan`）・音楽用ドライブの状態（`storage`）を 1 度ずつ送ります。以降は
`{"type": "player" | "scan" | "settings" | "storage", "payload": {...}}` の形で
変化を送ります。25 秒ごとに `ping` も送ります。

**画面側の送り直し**（`frontend/src/lib/api.js`）: サーバーに届く前に落ちた要求
（Safari の "Load failed"）は、150 ms 後に 1 度だけ送り直します。対象は、何度送っても
結果が変わらない要求に限ります（読み取り、再生・一時停止・シーク・音量・範囲再生、
リピート・再生順、設定、出力先、Bluetooth の電源・接続・切断・登録解除、
プレイリストの並び順、名前の変更、編集）。曲送り・曲戻し・再生の切り替え、
プレイリストへの追加・削除・移動・作成・削除は送り直しません。

### 3.6 デプロイ設定（`/etc/kotone/kotone.env`）

環境変数 `KOTONE_<項目名>` で指定します（`kotone/config.py`）。

| 項目 | 既定値 | 内容 |
|---|---|---|
| `HOST` / `PORT` | `0.0.0.0` / `8088` | 待ち受け |
| `CORS_ORIGINS` | 空 | 開発用。カンマ区切り |
| `MPD_HOST` / `MPD_PORT` / `MPD_PASSWORD` | `localhost` / `6600` / なし | MPD の接続先 |
| `MUSIC_DIR` | `/var/lib/kotone/music` | 音楽ディレクトリ。DB のパスはここからの相対パス |
| `DATA_DIR` | `/var/lib/kotone` | DB・キャッシュ・バックアップの置き場所 |
| `STATIC_DIR` | 自動検出 | ビルド済みフロントエンド。install.sh は `/opt/kotone/frontend/dist` を書く |
| `LOG_LEVEL` | `INFO` | |
| `AUTO_MIGRATE` | 有効 | 起動時にマイグレーションを適用する |

uvicorn の起動オプション（`kotone/__main__.py`）: ワーカー 1、アクセスログなし、
WebSocket の ping 間隔 20 秒・待ち 30 秒、keep-alive 75 秒、終了待ち 5 秒。

### 3.7 MPD の設定（`config/mpd.conf.template`）

- `replaygain "off"`、`mixer_type "software"`（ラウドネス補正は KOTONE が音量で当てるため）
- `auto_update "no"`（ライブラリの更新は KOTONE のスキャンから指示する）
- `audio_buffer_size "4096"`、`gapless_mp3_playback "yes"`、`bind_to_address "localhost"`
- 出力「USB DAC」: ALSA。`auto_resample` / `auto_format` / `auto_channels` を `no`
  （ビットパーフェクト）、`dop "no"`、`device` は指定なし（ALSA の default）。
  `dop` は KOTONE が実行時に `outputset` で切り替えます（4.10 節）。
- 出力「USB DAC (PCM)」: 「USB DAC」と同じ機器を指す 2 つ目の出力。`filters "dsd2pcm"`
  を通し、既定は無効。`device` は「USB DAC」と同じにする必要があります。
- フィルタ `dsd2pcm`: FFmpeg のフィルタ（`graph "anull"`）。中身は何もしませんが、
  FFmpeg のフィルタは PCM しか受け付けないため、MPD がその手前で DSD を PCM にします。
- 出力「Bluetooth」: ALSA の `bluealsa` デバイス。`auto_*` は `yes`、既定は無効
- 入力の `curl` は無効、デコーダは `ffmpeg` を有効

---

## 4. 機能一覧と操作方法

### 4.1 画面構成

下部に常にタブバーがあります（`TabBar.svelte`）。

| タブ | 画面 |
|---|---|
| 再生中 | 再生中画面（`/`） |
| ライブラリ | アルバム・アーティスト・ジャンル・年の一覧（`/library`） |
| プレイリスト | プレイリスト一覧（`/playlists`） |
| 検索 | 横断検索（`/search`） |
| 設定 | 設定とシステム情報（`/settings`） |

- 画面遷移はブラウザの履歴（History API）に積まれます。ブラウザの「戻る」で
  遷移をさかのぼれます（`router.svelte.js`）。一覧のスクロール位置は、戻ったときに復元します。
- 再生中画面以外では、画面の下にミニプレーヤーが出ます（`MiniPlayer.svelte`）。
  内容は再生・一時停止、次の曲、音量で、本体をタップすると再生中画面へ移ります。
- サーバーとの接続が切れている間は、画面上部に「サーバーと再接続中…」と出ます。
- テーマ（ダーク／ライト）と文字の大きさ（小・標準・大）を設定で変えられます。
- ホーム画面に追加してウェブアプリとして開いたときのステータスバーは、
  `apple-mobile-web-app-status-bar-style` を `default` にして、ページと重ねない単色の帯に
  しています（`index.html`）。帯の色は `theme-color` で、テーマを適用するたびに
  背景色 `--bg` へ合わせます（`stores.svelte.js` の `applyTheme`）。
  画面の上端に来る要素（`PageHeader.svelte`、再生中画面の `.now` など）は、ページが
  ステータスバーの下まで描かれる場合に備えて `--safe-top`（`env(safe-area-inset-top)`）の
  分だけ下げています。

### 4.2 再生中画面（`NowPlaying.svelte`）

- **アートワーク:** タップで拡大表示します。元の解像度を超えて拡大はしません（`ArtworkViewer.svelte`）。
- **背景（アンビエント表示）:** 再生中のアートワーク（small）を画面全体に敷き、
  `blur(48px) saturate(1.5)` でぼかして 1.3 倍に拡大します。上にテーマの背景色を
  半透明で重ね、下ほど濃くします（ダーク 30→45→70 %、ライト 55→70→85 %）。
  曲が変わると 0.6 秒で新旧を重ねて切り替えます。端末の「透明度を下げる」
  （`prefers-reduced-transparency: reduce`）がオンのときは、テーマの背景色だけにします。
  チップと下部のボタンは、背景の色が透けるよう半透明（60 %）にしています。
  設定「アンビエント表示」（`ambient_background`、既定オン）でオフにできます。オフのときと、
  設定を読み込む前は出しません（オフにしている人に一瞬だけ背景が見えないように）。
- **曲送り・曲戻し（スワイプ）:** アートワークの上を横にスワイプします。
  横に 60 px 以上動き、かつ縦の動きの 1.8 倍を超えたときだけ反応します。
  範囲の終端では左スワイプ（曲送り）を受け付けません（4.10 節）。
- **曲名:** 1 行で表示し、収まらないときだけ横にスクロールします。はみ出している
  ときはタップで全文を表示し、表示中はどこをタップしても閉じます。
- **ダイレクトサーチ:** アーティスト・アルバム・年・ジャンルの各チップをタップすると、
  その値で絞った画面へ移ります。
- **音声情報の行:** コーデック、サンプリングレート／ビット深度を表示します。
  さらに次の 2 つを条件付きで表示します。
  - ラウドネス補正がオンのときだけ、補正値。「アルバム」基準ならアルバム単位の値を出します。
    DSD をそのまま送っている曲では出しません（補正を止めているため）。
  - DSD の曲では、DAC へ実際に送っている形式（「DSD64 ネイティブ」「DSD64 DoP」
    「PCM 352.8kHz に変換」「PCM に変換（Bluetooth）」）。4.10 節の `output_format` です。
  - Bluetooth 出力のときは、使っているコーデック名。
- **操作ボタン**（左から）:
  - 再生順: 通常再生 → シャッフル（重複なし）→ ランダム（重複あり）の順に切り替え
  - 音量
  - 前の曲、再生／一時停止、次の曲（終端では無効表示）
  - リピート: なし → 範囲内 → 1 曲の順に切り替え
- **音量:** スピーカーのアイコンをタップすると、アイコンの上に縦のバーと数値が出ます。
  もう一度タップで消えます。音量の操作方法が「外部」のときはアイコンごと出しません（`VolumeControl.svelte`）。
  DSD をそのまま送っている曲（再生状態の `volume_locked`）では、バーを 100 で止めて操作できなくし、
  「DSD をそのまま DAC へ送っているため、音量は最大に固定しています。DAC かアンプで調整してください。」と出します。
- **シークバー:** ドラッグで再生位置を移動します。
- **その他のボタン:**
  - 「このアルバムを最初から再生」
  - 「この曲をプレイリストへ追加」
  - 「再生中のプレイリストを開く」（プレイリストを再生しているときだけ）
- **再生できなかったとき:** 出力を開けなかったなどの理由をトーストで表示します（4.10 節）。

### 4.3 ライブラリ（`LibraryView.svelte`）

- 上部で「アルバム」「アーティスト」「ジャンル」「年」の入口を切り替えます。
- **並べ替え**（`repository.py`）:
  - アルバム: アルバム名・アーティスト・年・ジャンル・追加日
  - アーティスト: 名前・追加日
  - 日本語は読み仮名にもとづく五十音順です（4.11 節）。
- **絞り込み**（シート。`FilterSheet.svelte`）:
  - 音質: ハイレゾ（48 kHz 超、または 16 bit 超）、CD 品質、DSD
  - フォーマット（コーデック）: ライブラリにあるものを表示します
  - **最近追加したアルバム:** 起点より後に追加されたアルバムだけを出します。
    起点は初回スキャンの直後に置くので、最初に取り込んだぶんは含みません（`stats.py`）。
  - 適用中の条件はチップで表示し、個別に外せます。
- **表示形式:** 「サムネイル」（複数列）と「1 列」を切り替えます。ライブラリ・
  アーティスト・ジャンル・年の画面で同じ設定を共有します（`AlbumLayoutToggle.svelte`）。
- **イニシャルサーチ:** 専用ボタンで全画面の表を開きます（`InitialSearch.svelte`）。
  - 「カナ」タブは五十音表（5 列。ゐ・ゑ を含む）、「英数・他」タブは A–Z と `#` です。
  - 各文字に件数を表示します。0 件の文字は押せません。
  - アルバム一覧では、アーティスト名とアルバム名のどちらの頭文字で引くかを切り替えられます。
    既定はアーティスト名で、選んだ方は次回に引き継ぎます。
  - 文字を選ぶと、**一覧を絞り込まずに**その文字の位置までスクロールします
    （頭出し）。該当が無ければその旨をトーストで表示します。
- **タブの「ライブラリ」を押すと:** 絞り込みを解除し、再生中の曲のアルバムの位置へスクロールします。
- 一覧は、条件が同じなら前回の結果を再利用して即座に表示します。ただし、取得した
  あとにスキャンが終わっていれば読み直します。
- **スキャンが終わったとき:** 表示中のライブラリ・アルバム・アーティスト・ジャンル・
  年の画面は、スピナーを出さずにその場で読み直します。アートワークの URL には
  ハッシュが入るので、差し替えた画像に切り替わります（`stores.svelte.js` の
  `scan.generation`。スキャンかラウドネス計測が running から idle になるたびに増えます）。

### 4.4 アルバム・アーティスト・ジャンル・年（ダイレクトサーチ）

- **アルバム画面**（`AlbumView.svelte`）: 曲をタップすると、アルバムを範囲にして
  その曲から再生します。「再生」でアルバムの先頭から再生します。
  - 各曲の「⋯」からタグの編集（4.8 節）を開きます。
  - 「プレイリストへ追加」を押すと選択モードになり、各曲の左にチェックボックスが出ます。
    最初は何も選ばれていません。「すべて選択／すべて解除」「やめる」があります。
  - アルバム情報の編集ボタンがあります。
- **アーティスト画面**（`ArtistView.svelte`）: そのアーティストの全曲と、収録アルバムの一覧です。
  - 「すべて再生」「シャッフル再生」があります。
  - 曲をタップすると、その曲のアルバムを範囲にして再生します。そこからさらに別の
    アーティストへ辿れます。
- **ジャンル・年の画面**（`ScopeView.svelte`）: 値の完全一致で絞ったアルバムと曲を出します。「すべて再生」があります。

### 4.5 プレイリスト

- **一覧**（`PlaylistsView.svelte`）:
  - 新規作成と m3u のインポートができます。
  - 左のつまみをドラッグして並べ替えます。マウスでもタッチでも動きます（`lib/reorder.js`）。
  - 「⋯」から名前の変更と削除を行います。削除の前に確認ダイアログを出します。
- **詳細**（`PlaylistView.svelte`）:
  - 「再生」で先頭から、曲をタップするとその曲から再生します。
  - 左のつまみのドラッグで曲順を変えます。
  - 曲ごとの「⋯」メニューは「名前の変更」「プレイリストに追加」「楽曲の削除」の 3 つです。
    「名前の変更」はタグの編集を開きます。「楽曲の削除」は曲名を示して確認します。
  - 「選択」で複数選択モードになります。選んだ曲をまとめて「追加」（別のプレイリストへ）、
    「削除」できます。
  - 「m3u で書き出し」があります。
  - 同じ曲を複数回入れられます。
- **保存:** 操作のたびに自動で保存します。明示的な保存操作はありません（`playlists.py`）。
- **再生中の追従:** 再生中のプレイリストを編集すると、MPD のキューも合わせて組み替えます
  （`PlaybackController.resync_scope`）。
  - 鳴っている曲が残っていれば、その曲は止めずに前後だけ入れ替えます。
  - 鳴っている曲を消した場合は、同じ位置から続けます。
- **m3u:** 書き出しは拡張 m3u（`#EXTM3U`、`#PLAYLIST:名前`、`#EXTINF:秒,アーティスト - 曲名`）です。
  読み込みは、音楽ディレクトリ内のパスをライブラリの曲に照合します。
- **追加のシート**（`AddToPlaylist.svelte`）: 既存のプレイリストを選ぶか、名前を入れて新規作成します。

### 4.6 検索（`SearchView.svelte`）

- 入力の 220 ms 後に、アーティスト・アルバム・曲をそれぞれ最大 30 件ずつ検索します。
  どれも部分一致で、照合する項目は次のとおりです（`repository.py`）。
  - アーティスト: 名前・読み仮名・ソートキー
  - アルバム: アルバム名・読み仮名・ソートキー・アルバムアーティスト名
  - 曲: 曲名・読み仮名・ソートキー・アルバム名
- 曲をタップすると、その曲のアルバムを範囲にしてその曲から再生し、再生中画面へ移ります。
- アーティスト・アルバムをタップすると、それぞれの画面へ移ります。

### 4.7 再生キュー（`QueueView.svelte`、`/queue`）

MPD のキューの中身を表示し、タップした曲を単独で再生します。
**画面内にこの画面へのリンクはありません**（7.1 節）。

### 4.8 タグ・読み仮名の編集

- **曲**（`TagEditor.svelte`）:
  - 曲名・読み仮名・ディスク番号・トラック番号・年・アーティスト（1 行に 1 名）・
    ジャンル（1 行に 1 つ）を直せます。
  - 読みは「自動生成に戻す」で、形態素解析の結果を取り直せます。
  - 「手動修正を解除」で、再スキャン時の自動値に戻します。
- **アルバム**（`AlbumEditor.svelte`）・**アーティスト**（`ArtistEditor.svelte`）: 読み仮名を直せます。
- **編集はタグ DB にだけ保存し、音源ファイルは書き換えません**（`editing.py`）。
  直した項目にはロックを立て、再スキャンで自動値に戻らないようにします。
  曲のロックは、音源ファイルが書き換わってタグを読み直したときにも効きます
  （`reading_locked` は曲名と読み、`tags_locked` はディスク番号・トラック番号・年を残す。
  `artists_locked` はアーティストの紐付けを残す）。
- アーティストの統合（`POST /edit/artists/merge`）は API だけで、画面はありません（7.2 節）。

### 4.9 設定画面（`SettingsView.svelte`）

上から次の順に並びます。

1. **ライブラリ:** 曲数などの統計、「スキャン」「完全に再スキャン」、前回の結果
2. **出力先**（`AudioOutput.svelte`）: 「USB DAC」「Bluetooth」のどちらか 1 つを選びます。
   「USB DAC (PCM)」は一覧に出さず、「USB DAC」として扱います（4.13 節）
3. **Bluetooth:**
   - 「Bluetooth を使う」（電源）
   - 「高音質コーデックを優先する」
   - 登録済みの機器: 接続中は「◯◯ で接続中」とコーデック名を表示。名前の下にアドレスを
     出します（同じ機種が並んでも見分けるため）。接続・切断・削除（確認あり）。
     登録済みかどうかは `registered`（4.13 節）で決めます
   - 「機器を探す」（12 秒）で近くの機器を探してペアリング
4. **再生・ラウドネス補正・ラウドネスの計測・ライブラリ・表示**の各設定（5 章）
   - ラウドネス補正には、この機能を知らない人向けの説明文があります。
   - 計測の欄には進捗と「未計測の曲を計測」「すべて測り直す」があります。
     開始前に、予想所要時間と計測方式を確認ダイアログで示します。実測値がまだ無いときは、
     先に 6 曲ほどを試しに測って見積もりを合わせます。
   - アーティストの区切り文字の欄には「実データの区切り文字を調べる」があります
     （区切り文字の候補ごとの件数と例を表示）。
5. **システム:** バージョンとスキーマ番号、MPD の接続状態と出力形式、DAC へ送っている形式
   （ALSA の hw_params が取れれば、その format とレートも）、音楽ディレクトリ、
   データ領域の使用量、外部ツール（rsgain・ffmpeg・形態素解析器）の有無

### 4.10 再生の仕組み（`playback.py`）

**スコープ（再生範囲）:** 再生を始めるとき、範囲（全曲・アルバム・アーティスト・
ジャンル・年・プレイリスト。検索などからの任意の曲リストは「選択した曲」）の
全曲を MPD のキューに読み込みます。

| 設定 | MPD の repeat | single | random | KOTONE の介入 |
|---|---|---|---|---|
| リピートなし | 0 | 0 | ― | 下の「範囲の終端」 |
| 範囲内リピート | 1 | 0 | ― | なし |
| 1 曲リピート | 1 | 1 | ― | なし |
| シャッフル（重複なし） | ― | ― | 1 | なし |
| ランダム（重複あり） | ― | ― | 0 | キューを `[再生中, 次の 1 曲]` に保ち、曲が変わるたびに次の曲を抽選して足す |

ランダムでは、直前の N 曲（設定 `random_avoid_last`）を抽選から外します。

**範囲の終端**（リピートなし・通常再生のとき）:

- 最後の曲で曲送り（ボタン・スワイプ）を受け付けません。画面のボタンも無効に見せます。
- 最後の曲が自然に終わると、範囲の先頭の曲を 0 秒・一時停止の状態で待機させます
  （NW-ZX300 に倣う）。停止の操作（`POST /player/stop`）で止めた場合は、この動きを
  しません（画面に停止ボタンはありません）。

**ラウドネス補正:** 曲が変わるたびに MPD の音量（`setvol`）を計算し直します。

```
実効音量 = 基準音量 × 10^((ゲイン dB + プリアンプ dB) / 20)
基準音量 = 音量スライダーの値（「外部」のときは 100）
```

- ゲインは、設定の「補正の基準」に応じて曲単位かアルバム単位の値を使います。
- クリッピング防止がオンなら、倍率を `1 / ピーク` 以下に抑えます。
- 倍率全体は 0.01〜4.0 に収め、結果の音量は 0〜100 に丸めます。
- 画面に出す音量はスライダーの値で、補正後の値ではありません。
- 曲の変わり目は 0.35 秒かけて音量を移します。スライダー操作は 0.12 秒で移します。
- 再生開始・曲送り・曲戻しでは、**MPD に指示する前に**次の曲の音量を入れておきます。
  - 次の曲は MPD の `nextsong` で求めます。
  - シャッフル中の曲戻しは、戻り先が分からないので先回りしません。
- 音量の操作方法やラウドネス補正の設定を変えると、その場で音量を計算し直します。
  出力先を切り替えたときも計算し直します（下の DSD の音量バイパスが変わるため）。

**DSD の音量バイパス:** DSD の曲（拡張子 `.dsf` `.dff`）を、出力「USB DAC」
（ビットパーフェクト側）で鳴らしている間は、MPD の音量を 100 に固定し、ラウドネス
補正を当てません。設定ではなく、いま有効な出力で決めます（`_dsd_bypass`）。

- 「USB DAC (PCM)」と Bluetooth では MPD が PCM に変換するので、DSD の曲にも
  音量とラウドネス補正が効きます。
- 「PCM に変換」を選んでいても `mpd.conf` に「USB DAC (PCM)」が無ければ、
  「USB DAC」で鳴るのでバイパスします。
- 出力が分からないとき（取得に失敗したとき）はバイパスしません。
- バイパスに入るとき・出るときは、音量をフェードせず一度で入れます。
- 曲送り・曲戻し・再生開始の先回りでは、行き先が DSD なら 100 を先に入れません。
  曲が変わってから入れます。今が DSD で行き先が PCM なら、PCM の音量を先に入れます。
- 自然な曲の変わり目で DSD から PCM へ移るときのために、DSD の曲の残りが 2 秒
  （`DSD_HANDOVER_SECONDS`）になったら、次の曲（`nextsong`）が PCM ならその音量を先に
  入れます。残り時間は 1 秒おきに `status` で確かめます（シーク・一時停止に追従するため）。
  そのため、DSD の曲の最後の 2 秒は MPD の音量が 100 ではありません（DSD の音は変わりません）。
  そのあとで前へシークしたら（MPD の `player` イベントで曲が変わっていないとき）、100 に戻して
  見張り直します。
- バイパス中は、MPD の外で音量が変わっても追随しません。スライダーの値は覚えておき、
  PCM の曲に戻ったら使います。
- 再生状態に `volume_locked`（バイパス中か）と `dsd_output`（設定値）を含めます。

**DSD の出力方式の反映**（`apply_dsd_output`）: 設定 `dsd_output` を MPD へ反映します。
起動時、MPD への再接続時、設定を変えたときに行います。同時に呼ばれても 1 本ずつ行います
（起動時は `start` と接続のイベントの両方から呼ばれるため）。

1. 出力「USB DAC」の属性 `dop` を、`dop` なら 1、それ以外なら 0 にします（値が同じなら送りません）。
2. USB DAC で聴いているときは、`pcm` なら「USB DAC (PCM)」、`native` / `dop` なら
   「USB DAC」を有効にします。同じ機器なので、先に今のほうを無効にします。
   Bluetooth で聴いているときは切り替えず、USB DAC を選んだときに方式に合うほうを有効にします。
3. 再生中で、出力を入れ替えるとき、または DSD の曲を鳴らしているときは、先に一時停止し、
   反映してから再開します（一時停止からの再開と同じく、止めた位置へ戻します）。
4. 最後に音量を計算し直します。

**DAC へ送っている形式**（`describe_output_format`、再生状態の `output_format`）:
MPD の `audio`（DSD は `dsd64:2` の形）、有効な出力、ALSA の hw_params から決めます。

| 状態 | `kind` | 表示の例 |
|---|---|---|
| DSD・USB DAC・hw_params の format が `DSD_` で始まる | `dsd_native` | DSD64 ネイティブ |
| DSD・USB DAC・hw_params の format が PCM | `dop` | DSD64 DoP |
| DSD・USB DAC (PCM) | `pcm_converted` | PCM 352.8kHz に変換（レートは hw_params。取れなければ 1bit のレート ÷ 8） |
| DSD・Bluetooth | `pcm_converted` | PCM に変換（Bluetooth） |
| PCM | `pcm` | PCM 44.1kHz（Bluetooth なら PCM（Bluetooth）） |

- hw_params は `/proc/asound/card*/pcm*p/sub*/hw_params` を読みます。`stream0` がある
  カード（USB オーディオ）だけを見て、`closed` でない最初のものを使います（`read_alsa_hw_params`）。
- hw_params が取れないとき（停止・一時停止中など）は、出力の `dop` 属性から推定し、
  `verified` を偽にします。

**曲頭のウォームアップ**（USB DAC のとき、`_start_with_warmup`）: 範囲やトラックを
選んで再生を始めるとき（`play_scope`・`play_tracks` など）、停止・一時停止の状態からなら、
無音で先に再生します。設定の時間（既定 600 ms）が過ぎたら曲頭へ戻します。
再生中でも、行き先の曲の形式が今の曲と違えば同じようにします。形式は MPD のキューの
`Format`（例 `44100:16:2`、DSD は `dsd64:2`）のサンプリングレートとチャンネル数で比べ、
どちらかが違えば「違う」とします。ビット深度は比べません。どちらかの `Format` が無ければ
違わないとみなします（`_format_differs`）。
無音にする前に、実行中の音量フェードを止めます。ウォームアップの間に、曲が変わった
知らせ（MPD の `player`）が届いても音量を戻しません。音量は曲頭へ戻したあとで入れます。
Bluetooth では行いません。DSD の音量バイパスになる曲でも行いません（`setvol 0` が
DSD に効かないため、曲頭が 2 回鳴る）。出力を開けなかったときは曲頭へ戻しません。
設定が 0 なら行いません。

**形式が変わる曲間**（`_sync_format_change_stop`）: 再生中・一時停止中に、次の曲
（MPD の `nextsongid`）の形式が今の曲と違えば、MPD を `single oneshot` にして、今の曲の
終わりで止まるよう構えます。MPD 0.24.4 では、曲が終わると次の曲の先頭で一時停止になり、
`single` は 0 に戻ります（7.4 節）。この一時停止を受けて（`_on_song_changed`）、
次の曲を曲頭のウォームアップで鳴らします。
- 構えを見直すのは、MPD の `player`・`playlist`・`options` のイベントのたびです。
  条件が崩れたら、`single` をリピートの設定どおり（1 曲リピートなら 1、ほかは 0）に戻します。
- 構えないとき: 1 曲リピート中、次の曲が無いとき、ウォームアップの設定が 0、出力が
  Bluetooth、次の曲が DSD の音量バイパスになるとき、形式が分からないとき。
- 曲の変わり目と見なすのは、再生中だったのに、構えた次の曲の先頭で一時停止したときだけです。
  一時停止中に利用者が曲を移しても、勝手に鳴らし始めません。
- `single` が 0 に戻った知らせ（`options`）が、曲が変わった知らせ（`player`）より先に
  届いても、構えを消しません。
- 曲間は、ウォームアップの時間に、前の曲の出力を閉じて開き直す時間を足した分だけ延びます。

**曲送り・曲戻し**（`next`・`previous`）: 再生中に、行き先の曲の形式が今の曲と違えば、
MPD の `next`・`previous` ではなく、行き先の位置を曲頭のウォームアップで鳴らします。
曲戻しで行き先が分からないシャッフル中と、3 秒を超えて再生していて曲頭へ戻すときは、
これまでどおりです。一時停止中の曲送りもこれまでどおりです。

**一時停止からの再開:** 止めた位置から 0.4 秒を超えてずれていたら、止めた位置へ戻します。
再開に失敗したときは戻しません。

**Bluetooth で鳴らし始めるとき:** 接続中のサンプリングレートを読みます。MPD の
Bluetooth 出力は、そのレートに固定します（`allowed_formats`。変換は MPD が行います）。

**再生できなかったとき:** 鳴らし始める前に、MPD の前回のエラーを消します。
新たに出たエラーは、再生状態の `error` として画面に送ります。表示する文面は次の 3 通りです。

- Bluetooth 出力を開けなかったとき: 「Bluetooth 機器へ音を送れませんでした。
  機器との接続を切って、つなぎ直してください。」
- ほかの出力を開けなかったとき: 「「出力名」を開けませんでした。機器の電源と接続を確認してください。」
- それ以外: 「再生できませんでした（MPD のメッセージ）」

**MPD の外で音量が変わったとき:** ほかのクライアントが音量を変えたら、その値を
新しいスライダーの値にします。音量の操作方法が「外部」のときは追随しません。

**MPD との接続:** 切れたら 1 秒から倍々に最長 30 秒の間隔で再接続します（`mpdclient.py`）。

### 4.11 ライブラリスキャン（`library/scanner.py`）

「スキャン」は変更のあったファイルだけを処理します。「完全に再スキャン」は全ファイルを
読み直します。スキャンは同時に 1 本しか走りません。

1. **探索:** 音楽ディレクトリを走査します。
   - 対象の拡張子: `.flac .mp3 .m4a .mp4 .aac .alac .ogg .oga .opus .wav .aiff .aif .aifc
     .wv .ape .wma .mpc .dsf .dff .m4b`
   - 名前が `.` で始まるファイル・フォルダは飛ばします。
2. **タグの取り込み:** mutagen で読みます。DSD（`.dsf` `.dff`）には DSD の印を付けます。
   ラウドネス計測は DSD の曲も対象にします（PCM に変換するときに補正に使うため）。
   rsgain は DSD を受け付けないので、DSD を含むアルバムは FFmpeg で測ります（7.4 節）。
3. **アーティストの分割:**
   - タグが複数値（Vorbis Comment や ID3 の TPE1）なら、そのまま使います。
   - 単一値なら、設定の区切り文字で分割します。
4. **読み仮名とソートキー:**
   - 読みは fugashi + unidic-lite で生成します。
   - ソートキーは比較用の文字列です（`text/sortkey.py`）。NFKC 正規化 → カタカナを
    ひらがなへ → 小書き文字を通常の文字へ → 濁点・半濁点を除く → 長音「ー」を直前の
    母音へ展開 → ラテン文字を小文字化、の順に作ります。
   - 並べるときは `ソートキー → 読み → 名前` の順に比較します。
   - 頭文字は、カナは五十音の 1 文字（あ〜ん、ゐ・ゑ を含む 48 文字）、英字は A–Z、それ以外は `#` です。
   - 手で直した値はロックされ、上書きしません。
5. **アルバムアーティストの補完:** ALBUMARTIST タグが無いアルバムを、収録曲から補います。
6. **削除された曲の整理:** 見つからなくなった曲を DB から消し、曲の無くなった
   アルバム・アーティストも片付けます。
7. **アートワーク:** 変わったアルバムだけ生成します。
   - 対象は、曲が追加・変更されたアルバム、アートワークがまだ無いアルバム、
     フォルダ画像が差し替わったアルバムです（完全な再スキャンでは全アルバム）。
   - フォルダ画像の差し替えは、アルバムの先頭の曲のフォルダで採用される画像の
     「ファイル名・サイズ・更新日時・変更日時（ctime）」をつないだ署名
     （`artwork.folder_sig`）を前回と比べて判定します。画像の中身は読みません。
     フォルダを読めないときは、変わっていないものとして扱います。
   - 作り直しても画像のハッシュが同じなら、署名と取得元（埋め込み／フォルダ）だけ
     更新してキャッシュは作りません。
   - 取得は次の順で試します。
     - 音源の埋め込み画像
     - 同じフォルダの `cover` / `folder` / `front` / `album` / `albumart` などの画像
     - 名前が合わなければ、フォルダ内で最大の画像
     - それも無ければ、FFmpeg で埋め込み画像を抽出
   - 短辺 300 / 800 / 1400 px の 3 階層を PNG で作ります（Pillow の LANCZOS）。
     元画像を超える拡大はしません。
   - 保存先は `artwork/<ハッシュ先頭 2 文字>/<ハッシュ>/` です。
   - 配信時は保存済みの画像を返すだけで、要求された階層が無ければ存在する最大の階層を返します。
   - 最後に、どのアルバムからも使われていないキャッシュのディレクトリを削除します
     （`ArtworkCache.prune`）。`<2 桁の 16 進>/<16 桁の 16 進>/` の形のものだけが対象です。
   - スキャンの結果に、画像が変わったアルバムの数（`artwork_updated`）を含めます。
   - スキャンが終わると、再生状態を配信し直します（再生中の曲のアートワークの
     ハッシュを画面へ届けるため。`context.py`）。
8. **ラウドネス計測:** 設定「スキャン時にラウドネスを計測する」がオンのときだけ行います（既定はオフ）。
9. **「最近追加」の起点:** まだ起点が無ければ、ここで置きます（初回スキャンの直後）。

**スキャンでライブラリを消さないための保護:**

- 音楽ディレクトリ自体が読めなければ、スキャンを中止します。
- 読めなかったディレクトリ・ファイルにある曲は、見つからなくても消しません。
- 1 曲も見つからないのに DB に曲があれば、ライブラリを空にせず中止します。
- 音楽用ドライブが読めない間は、スキャンもラウドネス計測も始めません（4.12 節）。

**ラウドネス計測**（`library/loudness.py`）:

- 設定画面・`kotone-cli measure-loudness`・スキャン時のいずれかで実行します。
- 計測済みの曲は測り直さないので、中断しても続きから再開できます。
- 計測には rsgain を使い、無ければ FFmpeg の `ebur128` を使います。どちらも無ければ補正が効かないだけで、再生はできます。
  - rsgain はタグを書かないモード（`-s s`）で動かし、アルバム単位で並列化します。
  - FFmpeg はアルバム内で並列化します。
- 基準は −18 LUFS（ReplayGain 2.0）です。
- 並列数の既定は、CPU コア数と 3 の小さい方です。
- ファイルに ReplayGain / R128 のタグがあれば、計測せずにその値を使います（設定で切り替え）。
- 計測速度は実測して記録し、所要時間の見積もりに使います。300 秒未満のサンプルは記録しません。

### 4.12 音楽用ドライブの見張りと自動復旧

**見張り**（`storage.py`、バックエンド内）: 10 秒ごと、および再生とスキャンの直前に、
次の 3 点を確かめます。

- マウント元のデバイスが消えていないか
- ext4 が緊急停止（`shutdown`）していないか
- 音楽ディレクトリを実際に読めるか（3 秒で打ち切り）

読めない間の動きは次のとおりです。

- 画面上部に赤い帯を出します（`StorageBanner.svelte`）。
- 再生（開始・再開・曲送り・曲戻し・範囲再生）を理由付きで断ります（HTTP 503）。
  一時停止は受け付けます。
- 帯には自動復旧の状態（復旧中・失敗・待機）も出します。
- 読めるようになると「音楽用ドライブを自動で復旧しました」などとトーストで知らせます。

**自動復旧**（`scripts/kotone-storage-recover`、root）:

- 起動するきっかけは 2 つです。
  - ドライブが現れたとき（udev）
  - タイマーの見回り（起動 3 分後から 2 分おき）
- 手順: 古いマウントを外す → `e2fsck -p`（ext 系のみ）→ fstab の指定で付け直す。
  付け直したら、実際に読めることを確かめます。
- 次の場合は手を出しません。
  - 健全なマウント（同じ ID のデバイスが他に見えていても触らない）
  - 起動から 120 秒以内
  - 見回りで見つけた、付いていないだけのドライブ（人が外した可能性があるため）
  - 同じデバイスのまま使用中で外せないとき
  - `e2fsck` が自動で直せない問題を見つけたとき
  - 同じ ID の候補が複数あるとき
  - 1 時間に 3 回を超えたとき
- 状態は `/run/kotone-storage/status.json` に書きます。ログは journal の `kotone-storage` です。

### 4.13 Bluetooth（`bluetooth.py`、`outputs.py`）

- Pi は**音を送る側**（A2DP Source）だけです。
  - `install.sh` は `bluealsa-aplay` を止め、bluealsa を `-p a2dp-source` で起動します。
  - bluealsa で有効にするコーデックは SBC・aptX・aptX HD・LDAC です。
    LDAC は品質 high で、電波状態に応じてビットレートを下げます（`--ldac-abr`）。
    SBC は `--sbc-quality=xq` です。
- 出力先は MPD の出力の有効／無効で切り替え、常に 1 つだけを有効にします。
  - 先に新しい方を有効にしてから、他を無効にします。ただし「USB DAC」と
    「USB DAC (PCM)」の間は同じ機器なので、先に今のほうを無効にします。
  - 一覧（`GET /outputs`）では「USB DAC (PCM)」を「USB DAC」に畳み込みます。どちらかが
    有効なら「USB DAC」が有効と見せ、`dsd_pcm`（PCM 変換側か）と `dop` を添えます。
    「USB DAC (PCM)」を直接選ぶことはできません。
  - Bluetooth 出力は bluez-alsa の `bluealsa` デバイスで、「最後に接続した機器」を指します。
  - **出力が 1 つも有効でないとき**（`OutputController.restore_if_none`）: MPD に接続するたび
    （DSD の出力方式の反映 `apply_dsd_output` の最初）に確かめ、最後に有効だった出力を
    有効にします。Bluetooth だったなら Bluetooth、それ以外か分からないとき（KOTONE ごと
    起動したとき）は USB DAC です。USB DAC は DSD の出力方式に合うほうを選びます。
    戻したら MPD の error を消します（起動時に MPD が「All audio outputs are disabled」を残すため）。
    最後に有効だった出力は KOTONE のメモリにだけ持ちます（一覧を作るたびに更新）。
- 機器の探索・ペアリング・接続は BlueZ の D-Bus API を直接使います。
  一覧に出すのは、音を出せる機器と、登録済みの機器です。音を出せる機器とは、
  A2DP Sink の UUID を持つ機器か、機器の種別（Class of Device）の大分類が
  Audio/Video の機器です（`_to_device`、`_is_audio_video_class`）。
- **登録済み**（`BluetoothDevice.registered`、API の `registered`）は、BlueZ の
  `Paired`・`Bonded`・`Trusted` のどれかが真の機器です。画面はこれで「登録済みの機器」と
  「近くの機器」を分け、一覧の並びも接続中 → 登録済み → 電波の強い順です。
- **登録の削除**（`POST /bluetooth/forget`）は、アダプタの `RemoveDevice` で BlueZ の記録を
  消します。接続中の機器は BlueZ が切断してから消します。機器側の登録は残ります。
- **高音質コーデックの優先**（設定がオンのとき）: 画面からペアリング・接続した 1 秒後に、
  使えるうちで一番上位のコーデックへ切り替えます。優先順は LDAC → aptX HD → aptX → AAC → SBC です。
- 接続中のコーデックは 5 秒間キャッシュします。再生中画面と設定画面に表示します。
- **チップの自動復旧**（`scripts/kotone-bluetooth-recover`、root、1 分おき）:
  カーネルのログで、最後のファームウェア読み込みより後に HCI Reset の失敗
  （`Opcode 0x0c03 failed`）があり、アダプタの電源が切れていれば、`hci_uart_bcm`
  ドライバを付け直してファームウェアを読み込み直します。上限は 1 時間に 3 回です。
  利用者が電源を切っただけのときは、リセットの失敗が無いので何もしません。
- Bluetooth の操作の失敗は、画面に理由を出します。電源の切り替えやペアリングなどの
  想定した失敗は 400、BlueZ からのそれ以外のエラーは 502 です（`_guard`）。

### 4.14 コマンドラインツール（`kotone-cli`、`cli.py`）

| コマンド | 内容 |
|---|---|
| `migrate` | DB マイグレーションを適用 |
| `scan [--full]` | ライブラリスキャン |
| `measure-loudness [--remeasure]` | ラウドネス計測（中断・再開可） |
| `analyze-artists [--examples N] [--json]` | ARTIST タグの区切り文字の候補を集計 |
| `rebuild-readings` | 読み仮名とソートキーを作り直す |
| `backup` | DB のバックアップ（10 世代まで保持） |
| `stats` | ライブラリの統計 |
| `settings [キー [値]]` | 設定の一覧・表示・変更 |

Pi 上では `sudo -u kotone kotone-cli <コマンド>` で実行します（`docs/install.md`）。

---

## 5. 設定項目

画面の設定はバックエンドの定義（`kotone/settings.py` の `SETTING_SPECS`）から自動で作ります。
値は SQLite の `settings` テーブルに JSON で保存します。廃止された設定の値は読み飛ばします。

| キー | 画面の名前 | 型・選択肢 | 既定値 | 画面の場所 |
|---|---|---|---|---|
| `volume_control` | 音量の操作方法 | `kotone`（画面のスライダー）/ `external`（アンプ側で調整。MPD を最大に保つ） | `kotone` | 再生 |
| `dsd_output` | DSD の出力方式 | `pcm`（PCM に変換。音量を操作できる）/ `native`（ネイティブ）/ `dop`（DoP） | `pcm` | 再生 |
| `startup_warmup_ms` | 曲頭のウォームアップ (ms)（再生開始と、形式が変わる曲間・曲送りに使う） | 整数 0〜3000 | 600 | 再生 |
| `gapless_enabled` | ギャップレス再生 | 真偽 | オン | 再生（**効果なし。7.1 節**） |
| `random_avoid_last` | ランダム時に直前の曲を避ける数 | 整数 0〜20 | 1 | 再生 |
| `loudness_enabled` | ラウドネス補正 | 真偽 | オン | ラウドネス補正 |
| `loudness_mode` | 補正の基準 | `track`（トラック単位）/ `album`（アルバム単位） | `track` | ラウドネス補正 |
| `loudness_preamp_db` | プリアンプ (dB) | 小数 −15〜15 | 0.0 | ラウドネス補正 |
| `loudness_clip_prevention` | クリッピング防止 | 真偽 | オン | ラウドネス補正 |
| `rsgain_enabled` | スキャン時にラウドネスを計測する | 真偽 | オフ | ラウドネスの計測 |
| `use_replaygain_tags` | ファイルの ReplayGain タグを使う | 真偽 | オン | ラウドネスの計測 |
| `loudness_true_peak` | トゥルーピークで計測する | 真偽 | オフ | ラウドネスの計測 |
| `loudness_concurrency` | ラウドネス計測の並列数 | 整数 0〜16（0 は自動） | 0 | ラウドネスの計測 |
| `artist_separators` | アーティスト名の区切り文字 | 文字列のリスト | `;` ` / ` `／` `、` | ライブラリ |
| `ignore_leading_article` | 先頭の The / A を無視して並べる | 真偽 | オフ | ライブラリ |
| `scan_on_start` | 起動時にライブラリを再スキャンする | 真偽 | オフ | ライブラリ |
| `default_library_sort` | ライブラリの既定ソート | `album` / `artist` / `genre` / `year` / `added` | `album` | 表示 |
| `album_layout` | アルバム一覧の表示形式 | `grid`（サムネイル）/ `list`（1 列） | `grid` | 表示（ライブラリのボタンでも切り替え） |
| `theme` | テーマ | `dark` / `light` | `dark` | 表示 |
| `ambient_background` | アンビエント表示 | 真偽 | オン | 表示 |
| `font_size` | 文字の大きさ | `small` / `normal` / `large` | `normal` | 表示 |
| `bluetooth_prefer_quality` | 高音質コーデックを優先する | 真偽 | オン | Bluetooth のカード |
| `initial_search_by` | 頭文字で絞り込む対象 | `artist` / `album` | `artist` | イニシャルサーチの画面 |

- 範囲外の数値は最小・最大に丸めます。選択肢に無い値はエラーになります。
- 音量の操作方法・ラウドネス補正の 4 項目を変えると、再生中の音量をその場で計算し直します（`api/system.py` の `VOLUME_SETTINGS`）。
- DSD の出力方式を変えると、MPD の出力へその場で反映します（4.10 節）。
- 設定の変更は WebSocket で全画面に配られ、再読み込みなしで反映されます。
- デプロイ設定（環境変数）は 3.6 節を見てください。

---

## 6. インストール・起動・更新

### 6.1 インストール

```bash
git clone https://github.com/okinu-chan/kotone.git
cd kotone
sudo ./install.sh --music-dir /mnt/music
```

**`install.sh` のオプション**

| オプション | 内容 |
|---|---|
| `--music-dir PATH` | 音楽ディレクトリ（既定 `/var/lib/kotone/music`） |
| `--port PORT` | Web UI のポート（既定 8088） |
| `--prefix PATH` | アプリの配置先（既定 `/opt/kotone`） |
| `--repo URL` | clone 元（リポジトリの外から実行したときに使う） |
| `--with-rsgain` | apt に rsgain が無いとき、GitHub のリリース（v3.6）から入れる |
| `--no-rsgain` | rsgain を入れない |
| `--no-mpd-config` | `/etc/mpd.conf` を書き換えない |

**`install.sh` が行うこと**（順に）

1. 事前確認（root か、apt があるか、アーキテクチャ、Python のバージョン）
2. apt で依存パッケージを入れる
3. Bluetooth の設定
   - `/etc/bluetooth/main.conf` の `AutoEnable` を有効にする
   - `bluealsa-aplay` を止める
   - bluealsa の起動オプションを上書きする（drop-in）
4. rsgain を入れる（4.11 節の条件）
5. サービス用ユーザー `kotone` を作り、`audio` グループに入れる
6. ディレクトリを用意する
7. アプリを `/opt/kotone` に置く（git の履歴ごと。リポジトリの外から実行した場合は clone する）
8. Python の仮想環境を作り、`pip install`
9. `/etc/kotone/kotone.env` を作る（既にあれば残す）
10. `/etc/mpd.conf` を作る（元の設定は退避する）。`mpd.socket` を止め、`mpd` を有効化・再起動する
11. systemd ユニットを入れる
    - `kotone.service`、`kotone-update`、`kotone-cli`
    - ドライブ自動復旧のスクリプト・サービス・タイマー・udev ルール
12. サービスを有効化・起動し、アクセス先の URL を表示する

インストール後、ブラウザで `http://<Pi のホスト名またはIP>:8088/` を開きます。
USB DAC を指定する場合は `/etc/mpd.conf` の `device` を書き、MPD を再起動します
（`docs/install.md` 3.1）。「USB DAC」と「USB DAC (PCM)」の両方に同じ値を書きます。

### 6.2 起動・停止・状態確認

| 目的 | コマンド |
|---|---|
| 状態 | `systemctl status kotone` / `systemctl status mpd` |
| 再起動 | `sudo systemctl restart kotone` |
| ログ | `journalctl -u kotone -f`（ドライブ自動復旧は `journalctl -t kotone-storage`） |
| 応答確認 | `curl http://localhost:8088/api/health` |

### 6.3 更新（`sudo kotone-update`）

処理は次の順です。

1. DB をバックアップする
2. ローカルの変更を `git stash` する
3. `git pull --ff-only`
4. `pip install` し直し、`/opt/kotone` をサービス用ユーザーの持ち物に戻す
5. `kotone-update` 自身と `kotone-cli` を `/usr/local/bin` に入れ直す
6. ドライブ自動復旧のファイルを入れ直す
7. マイグレーションを適用する
8. タイマーを有効化し、`kotone` を再起動する

`/etc/mpd.conf` は書き換えません。2026-10-25 より前に入れた環境で DSD の「PCM に変換」を
使うには、`config/mpd.conf.template` の「USB DAC (PCM)」の出力と `dsd2pcm` のフィルタを
`/etc/mpd.conf` へ手で足し、MPD を再起動します（`docs/install.md` 3.1）。

自動では更新しません。`/opt/kotone` は `kotone` ユーザーの持ち物で、このスクリプトは
root で動きます。git がこれを拒まないよう、このリポジトリに限って `safe.directory`
を指定して操作します。

### 6.4 アンインストール

`sudo ./uninstall.sh` はアプリとサービスを消し、データは残します。
`--purge` を付けるとデータ・設定・サービス用ユーザーも消します。**音楽ファイルは消しません。**
`/etc/mpd.conf` は退避しておいた元の設定に戻します。

### 6.5 開発

```bash
# バックエンド
cd backend
python -m venv .venv && .venv/bin/pip install -e ".[dev]"
.venv/bin/python -m pytest        # テスト
.venv/bin/python -m ruff check kotone tests

# フロントエンド（Node.js が必要。ビルド結果 dist/ をコミットする）
cd frontend
npm install
npm run build
```

`frontend/index.html` と `frontend/dist/index.html` は `.gitattributes` で LF に固定しています。
元が CRLF だと、Vite が `<script>` 行を除くときに単独の CR を残します。単独の CR は Git が
正規化できないため、Pi のクローンでは常に変更ありと判定され、`kotone-update` の pull が止まります。

---

## 7. 既知の不具合と未実装の機能

### 7.1 コードで確認した不具合・不整合

| 内容 | 根拠 |
|---|---|
| 設定「ギャップレス再生」（`gapless_enabled`）は画面に出るが、バックエンドのどこからも読まれず、切り替えても何も変わらない | `settings.py` に定義があるだけで、他のモジュールから参照されていない |
| 設定「起動時にライブラリを再スキャンする」の説明文が「ウォッチャー経由」に触れているが、ファイルを見張る仕組みは無い | `settings.py` の説明文。ウォッチャーの実装は無い |
| 再生キュー画面（`/queue`）へのリンクが画面のどこにも無い。URL を直接開けば表示される | `router.svelte.js` に経路があるが、遷移させるコードが無い |
| シャッフル中の曲戻しでは、次の曲の音量を先回りして入れない。Bluetooth などバッファの深い出力では、補正後の音量になるまで遅れる | `PlaybackController.previous`（MPD がどの曲へ戻すか分からないため） |
| `install.sh` の `--unattended` は受け付けるが、何にも使われていない | `install.sh` で変数を設定するだけ |
| 高音質コーデックの優先順に AAC があるが、bluealsa の起動オプションで AAC を有効にしていないため、AAC は選ばれない | `bluetooth.py` の `CODEC_PRIORITY` と `install.sh` の bluealsa の `ExecStart` |
| 停止の状態から再生ボタン（`toggle`・`play`）で鳴らし始めるときは、ウォームアップをしない。範囲を鳴らし終えたあとは先頭で一時停止になるので、停止の状態になるのは停止ボタンを押したときなど | `PlaybackController.toggle`・`play` は `mpd.play()` を直接呼ぶ |
| 一時停止からの再開では、ウォームアップをしない。MPD は一時停止中に機器を閉じるので、USB DAC 直結では再開時に DAC が同期し直す可能性がある（確かめていない） | `_resume` |
| 範囲を鳴らし終えて先頭で待機するとき、先頭が DSD の曲で音量バイパスになると、無音にするための `setvol 0` が効かず、`play` から `pause` までのごく短い間が最大音量で鳴る | `_return_to_scope_top`（DSD に音量が効かないことは 7.4 節） |

### 7.2 未実装の機能（要件・設計メモにあるが、コードに無いもの）

| 内容 | 状態 |
|---|---|
| アーティストの統合 | API（`POST /edit/artists/merge`）はあるが、画面から使う手段が無い |
| タグ編集の音源ファイルへの書き戻し | 行わない方針（`editing.py`）。DB にだけ保存する |
| 認証 | 無い。家庭内 LAN 専用 |

### 7.3 実装しないと決めているもの（`docs/requirements.md` 6 章）

- DLNA / AirPlay / Chromecast などの外部連携
- 複数台の Pi・マルチルーム
- スマホのネイティブアプリ
- EQ / トーンコントロール
- 歌詞表示
- クロスフェード（取り下げ済み。8 章）

### 7.4 実機で観測したが、コードでは確認できない事象

以下は Pi 上のコマンド出力で確認した事実で、原因は調べていません。

- `bluetoothctl info` で、JBL Tour Pro 3 と NW-ZX300 がどちらも `Paired: yes` /
  `Bonded: no` と表示される。JBL Tour Pro 3 では、リンクキーが保存されず、
  登録が失われることが繰り返し起きた。
- 2026-11-20 の `bluetoothctl info` では、登録されている 5 台（EAH-AZ100 2 台、JBL Tour Pro 3、
  NW-ZX300、Echo Dot）がすべて `Paired: no` / `Bonded: no` / `Trusted: yes` だった。
  `/var/lib/bluetooth/<アダプタ>/<機器>/info` に `[LinkKey]` は無い。この状態でも接続はできる。
- bluez-alsa は、再生の開始と終了のたびにログへ `PCM drop` を出すことがある。
- **DSD の再生（2026-10-25、Raspberry Pi 4B + Topping E50 II、MPD 0.24.4）:**
  自作の DSD64 試験音（1 kHz・−30 dBFS の .dsf と .dff）で確かめた。
  - E50 II は ALSA に `DSD_U32_BE` の altset を出す（`/proc/asound/card1/stream0`）。
    `dop "no"` で DSD64 を鳴らすと、hw_params は `DSD_U32_BE` / 88200 Hz。
  - 出力属性 `dop` は `outputset` で実行時に変えられ、次に出力を開いたときから効く。
    `dop=1` では hw_params が `S32_LE` / 176400 Hz になる。
  - 「USB DAC (PCM)」では `S32_LE` / 352800 Hz。PCM の曲は元のレートのまま。
  - MPD のソフトウェア音量は DSD を変えない。ファイルへ書き出す出力（`pipe`）で、
    音量 50 と 100 の出力がバイト単位で一致し、元の DSD のビット列とも一致した。
  - 出力側の `format "*:24:*"` で PCM にしても、変換は音量より後ろで行われ
    （ログ: `in=dsd64:2 -> f=dsd64:2 -> out=352800:24:2`）、音量は効かなかった。
    `dsd2pcm` フィルタを通すと音量より前で PCM になり（`f=352800:24:2`）、音量 50 で
    −18.5 dB 下がった。変換後の振幅は元と同じ（−30.0 dBFS）。
  - `dsd2pcm` フィルタを通した PCM の曲は 32bit に広げられるが、値は 16bit・24bit とも
    ビットをずらしただけと一致した（ノイズの FLAC で比較）。
  - 同じ機器を指す 2 つの出力は、鳴っている最中に入れ替えると新しいほうが開けず、
    `Failed to open audio output` で一時停止した。一時停止中・停止中なら入れ替えられる
    （一時停止中は MPD が機器を閉じ、hw_params が `closed` になる）。
  - rsgain は .dsf を「not of a supported type」として受け付けず、アルバムごと失敗する。
    KOTONE は FFmpeg の ebur128 に切り替えて測れる。試験音の DSD は −29.0 LUFS と出た
    （1bit の超高域ノイズを含むため、同じ振幅の正弦波だけの場合より約 1 dB 大きい）。
  - KOTONE の画面からの操作（PCM 44.1k → DSF → DFF → PCM 96k のギャップレス、曲送り・曲戻し、
    シャッフル、再生中の方式の切り替え）で、3 方式とも上の hw_params のとおりになった。
    PCM 変換では DSD の曲にも音量とラウドネス補正が効いた（スライダー 20 → 78、10 → 39）。
  - DSD から PCM へのギャップレスの変わり目で、曲が変わってから音量を入れると、MPD の音量が
    100 のままの時間が 20 ms 前後あった（20 ms おきの `status` で観測）。出力を開き直して
    バッファを埋めるので、その分の PCM が 100 で処理されると考えられる。
  - DSD の曲でシークすると、MPD の `elapsed` が 2 秒ほど止まってから進み始めた（ネイティブ）。
  - Bluetooth で DSD を鳴らしたときの音量は確かめていない。Bluetooth の出力は形式の変換を
    出力側（音量より後ろ）で行う設定なので、上の結果からは音量が効かないと考えられる。
- **FiiO KA17 を DDC にした構成（2026-11-29、Pi → USB → KA17 の S/PDIF → E50 II、MPD 0.24.4）:**
  - KA17 の S/PDIF 出力は UAC2 のときだけ使える（利用者による）。dmesg では high-speed で
    認識される。UAC1 では full-speed と `not running at top speed` が出る。
  - ALSA のカード名は `KA17`。`mpd.conf` の `device` が E50 II のカード名（`hw:II,0`）の
    ままだと `No such device` で開けない。
  - `/proc/asound/card1/stream0` のレートは 44.1・48・88.2・96 kHz だけ（S32_LE・S16_LE・
    `DSD_U32_BE`）。`aplay` で 176.4 kHz・192 kHz を求めても 96 kHz で開く。MPD
    （`auto_resample "no"`、`hw:` 指定）は 24/192 の試験ファイルをエラーを出さずに 96 kHz へ
    変換して送った（status の `audio` は `192000:24:2`、hw_params は 96000）。
  - KA17 の表示の「DSD 2.8M」は、Pi が KA17 を一度も開いていない間に出ていた。KOTONE から
    鳴らしている間は、KA17 と E50 II の表示のレートが一致した（利用者による）。
  - 聴感（利用者による。ウォームアップ 0）: 一時停止から再開しても途切れなかった（MPD が
    機器を約 10 秒閉じていた）。同じ形式の曲間も途切れなかった（機器は開いたまま）。
    形式が変わる曲間では途切れた（96k → 44.1k、44.1k → 96k）。
  - 44.1 kHz の 24bit から 16bit へのギャップレスの曲間で、MPD は ALSA の機器を開いたまま
    続けた（`/proc/asound/card1/pcm0p/sub0/status` の `trigger_time` が変わらなかった）。
    どちらも `S32_LE` / 44100 で開いていた。
  - KOTONE 726faa0 で、44.1k → 96k → 44.1k の曲の変わり目、96k への曲送り、44.1k への曲戻しの
    どれも、音量 0 のまま機器を開き直し、ウォームアップ（600 ms）のあとで曲頭へ戻ってから
    音量を戻した（10 ms おきの `status` と hw_params で確認）。
  - `single oneshot` で鳴らしていた曲が終わると、次の曲の先頭（`elapsed` 0）で一時停止になり、
    `single` は 0 に戻った。`nextsongid` は `oneshot` の間も返る。
  - KA17 を使っている間に、カーネルが snd-usb-audio の警告を出したことがある（
    `URB ... submitted while active`、`Unable to submit urb #6: -16`、曲を切り替えていた
    ときに 1 回）。音に出たかは分からない。
- **E50 II の USB 直結で、形式が変わる曲間（2026-11-29、KOTONE f14157d、ウォームアップ 600 ms）:**
  - 44.1k → 96k → 44.1k の曲の変わり目、96k への曲戻し、44.1k への曲送りのどれも、音量 0 のまま
    機器を開き直し、ウォームアップのあとで曲頭へ戻ってから音量を戻した（10 ms おきの `status` と
    hw_params で確認）。利用者が聴いて、どの曲間でも曲頭が欠けなかった。
  - レートが変わっても E50 II は USB から切断されず、ALSA の PCM を開き直すだけだった
    （dmesg に切断・再認識が無い）。
  - 曲の終わりで止めるたびに、カーネルが `xhci_hcd ... ERROR Transfer event for disabled endpoint
    slot 3 ep 1` を 1 回出した。KA17 でも止めたときに出ていた。
  - MPD を再起動すると、出力が 3 つとも無効の状態で立ち上がった（3 回とも。KOTONE が接続する
    前の、起動の 0.06 秒後から）。状態ファイルには「USB DAC (PCM)」が有効と書かれていた。
    `mpd.conf` で `enabled "no"` の出力（「USB DAC (PCM)」と「Bluetooth」）は、状態ファイルで
    有効になっていても有効に戻らない。状態ファイルの 0 は効く（「USB DAC」は無効になった）。
    一時停止の状態で立ち上がった MPD の status には `error: All audio outputs are disabled` が残る。
- Technics EAH-AZ100 は、ペアリングモードでの探索に対して名前と種別
  （`Class: 0x00240404`、Audio/Video のヘッドセット）だけを返し、サービス UUID を
  1 つも返さない（2026-10-15、未ペアリングの状態で確認）。

### 7.5 古くなった文書の記述

[docs/design-notes.md](docs/design-notes.md) には、いまのコードと合わない記述があります。

| 設計メモの記述 | いまのコード |
|---|---|
| rsgain を `custom -s i` で実行 | `-s s`（タグを書かない）（`library/loudness.py`） |
| ラウドネス計測は FFmpeg の `ebur128`、`--with-rsgain` は未計測 | rsgain が主で、FFmpeg は予備。rsgain は apt にあれば既定で入る（`install.sh`） |
| クラス名 `RandomModeDriver` / `LoudnessCompensator` | その名前のクラスは無い。処理は `PlaybackController` にある |
| 頭文字は あ/か/さ… の「行」 | 五十音の 1 文字単位（マイグレーション 0003） |
| テーブル `artwork_cache` | `artwork` と `artwork_files` |
| 実効音量の式にクリッピング防止と上限・下限が無い | 4.10 節の式 |

[docs/install.md](docs/install.md) の「初回スキャンではラウドネス計測が支配的」という記述も古くなっています。
いまはスキャン時の計測は既定でオフです（`rsgain_enabled`）。

---

## 8. 設計判断とその理由

利用者の要望や実機での不具合をきっかけに決めたことです。理由はコード内の
コメントに残っているものを要約しています。

### 再生

| 判断 | 理由 | 根拠 |
|---|---|---|
| クロスフェードを提供しない（機能ごと取り下げ） | 曲の変わり目に「ジー」というノイズが数秒乗った。ラウドネス補正のオン・オフに関係なく出た。MPD のクロスフェードは 2 曲を同じ形式に揃えてから混ぜるので、ビットパーフェクトのために出力形式を固定していない構成と相性が悪い。固定すれば全曲がリサンプリングされ、ハイレゾ・DSD を持つ環境で折り合わない | `settings.py`、マイグレーション 0004 |
| 範囲の終端では曲送りを受け付けない | 受け付けると MPD がキューを使い切って止まり、「再生していません」の表示になって、聴いていたアルバムへ戻る手がかりが消える。スワイプは指が滑っただけでも起きる | `PlaybackController.next` |
| 鳴らし終えたら範囲の先頭で一時停止して待つ | NW-ZX300 に倣う。再生ボタンひとつで頭から聴き直せる | `_return_to_scope_top` |
| シャッフル（重複なし）とランダム（重複あり）を別の機能にする | 往年のウォークマンの「ランダム」を再現する。MPD の random は一巡するまで重複しないので、ランダムは独自に実装する | `playback.py` |
| ランダムは次の 1 曲を先にキューへ入れる | MPD のギャップレス機構をそのまま使える | `playback.py` |
| 形式が変わる曲間では、前の曲の終わりで MPD を止め（`single oneshot`）、ウォームアップしてから次の曲を鳴らす | 形式が変わると MPD は出力を開き直し、DAC が同期し直すあいだ音が出ない。プリギャップの短い曲では先頭が欠ける。変わり目は MPD の中で起きるので、曲が変わったと知ってから無音にしても間に合わない。DDC（FiiO KA17）を挟んでも、レートが変われば同期し直しは避けられなかった（7.4 節）。出力のレートを固定すればビットパーフェクトでなくなる。利用者は USB DAC 直結のままソフトで解決することを望んだ（2026-11-29） | `_sync_format_change_stop`、`_on_song_changed` |
| 形式が変わる曲送り・曲戻しは、MPD の `next`・`previous` ではなく行き先の位置をウォームアップで鳴らす | 曲の変わり目と同じく、出力の開き直しで曲頭が欠ける。行き先の曲は分かっている（`nextsong`、曲戻しは位置から計算） | `next`、`previous` |
| 形式はサンプリングレートとチャンネル数で比べ、ビット深度は比べない | 44.1 kHz の 24bit から 16bit への曲間で、MPD は ALSA の機器を開いたまま続けた（7.4 節）。DAC は同期し直さないので、止めると曲間が延びるだけ | `_format_differs` |
| 再生中のプレイリストの編集をキューへ反映する | 画面の一覧と実際に鳴る順番が食い違うため | `resync_scope` |

### 音量・ラウドネス補正

| 判断 | 理由 | 根拠 |
|---|---|---|
| 計測値は DB に持ち、音源ファイルには書かない。補正は MPD の音量で当てる | 利用者の原盤ファイルを書き換えない | `library/loudness.py` |
| ラウドネス計測は通常のスキャンから切り離し、既定でオフ。中断・再開できる | 18,000 曲規模では長時間かかる。先に取り込んで再生できる状態にする | `settings.py` |
| rsgain をアルバム単位で並列化し、並列数の既定は最大 3 | 実測で FFmpeg より約 1.8 倍速い。Pi 4B ではメモリ帯域が先に上限になる | `library/loudness.py` |
| 曲の変わり目の音量を 0.35 秒かけて移す | 一気に切り替えると段差が「プツッ」と聴こえる（隣り合う曲で 29 dB 差の例あり） | `playback.py` |
| 曲送り・再生開始の前に次の曲の音量を入れておく | MPD は出力バッファを一瞬で埋め直す。後から音量を変えると、埋まった分は前の曲の音量で鳴る。Bluetooth では約 1.1 秒ずれていた | `_preset_loudness` |
| 音量スライダーはアイコンをタップして出す縦バー。操作ボタンと同じ並びに置き、バーは上に出す | 横バーを常に出すと曲名を押しのける。下に置くと iPhone 15 Pro / Safari ではスクロールしないと届かない | `VolumeControl.svelte`、`NowPlaying.svelte` |
| 音量の操作方法が「外部」なら MPD を最大に保ち、設定を変えたらその場で反映する | アンプ側で音量を取る構成でデジタル減衰を避ける。以前は次の曲まで下げた音量のまま残っていた | `playback.py`、`api/system.py` |
| ラウドネス補正の値は、補正がオンのときだけ、基準に合った値を表示する | オフのときの値や、使っていない基準の値は、鳴っている音と関係がない | `NowPlaying.svelte` |
| DSD をそのまま送る曲では音量を 100 に固定し、ラウドネス補正を止め、スライダーを止めて理由を出す | MPD のソフトウェア音量は DSD を素通しにする（7.4 節）。スライダーが動くのに音が変わらないと、壊れているように見える。100 にしておけば、将来 MPD が DSD に音量を掛けるようになっても DSD のまま届く | `_dsd_bypass`、`VolumeControl.svelte` |
| DSD の出力方式の既定は「PCM に変換」 | アナログの音量つまみが無い DAC 直結や高感度のイヤホンで、DSD の曲が最大音量で鳴らないようにする。音量 100 固定になるのは、利用者がネイティブか DoP を選んだときだけ（2026-10-25、依頼者が決定） | `settings.py` |
| DSD の曲の終わる 2 秒前に、次の PCM の曲の音量を入れる（依頼書の「DSD 再生中は 100 に固定」から外れる） | 曲が変わってから入れると、開き直した出力のバッファが 100 のまま埋まり、PCM の曲の頭が最大音量で鳴る（7.4 節）。DSD には音量が効かないので、終わり際に下げても DSD の音は変わらない。最後の 2 秒以外は 100 に保つ | `_hand_over_from_dsd` |
| 行き先が DSD のときは、曲送りの前に 100 を入れない。DSD から PCM へは先に下げる | DSD には音量が効かないので、DSD が鳴っている間に何を入れても音は変わらない。逆に 100 を先に入れると、捨てられる前の PCM の曲が一瞬だけ最大音量で鳴る | `_preset_loudness` |
| バイパスの出入りではフェードしない | DSD 側では音量が効かないので段差が生まれない。DSD から PCM へフェードすると、PCM の曲の頭が最大音量から下りてくる | `_apply_loudness` |
| ウォームアップの間は、曲が変わった知らせで音量を戻さない | 別の曲を選んで鳴らし始めると、その知らせが無音の最中に届き、曲の変わり目の音量フェード（0.35 秒）が曲頭へ戻す前に終わっていた。先行再生の 0.4 秒ほどが聴こえてから曲頭へ戻っていた（2026-11-29、10 ms おきの `status` で観測。音量 0 → 100 が 0.33 秒で終わり、その 0.16 秒後に曲頭へ戻った） | `_start_with_warmup`、`_on_song_changed` |
| ウォームアップの無音の前に、実行中の音量フェードを止める | 音量を変えた直後（フェード 0.12 秒の最中）に再生を始めると、フェードが無音の上から音量を戻し続け、終わった値を外部からの変更と誤認してスライダーの値が変わった（実機で 8 回中 8 回、20 → 78） | `_start_with_warmup` |
| 出力が分からないときはバイパスしない | DSD がそのまま出るなら音量はどのみち効かず、PCM に変換されるならユーザーの音量が効く。どちらでも 100 に上げるより大きくならない | `_dsd_bypass` |
| DSD の曲を計測対象から外さない | PCM に変換するときは補正に使う。そのまま送るときはバイパスで使わない | `library/scanner.py`、`_dsd_bypass` |

### 出力・Bluetooth

| 判断 | 理由 | 根拠 |
|---|---|---|
| 出力先は常に 1 つだけ有効にする | MPD は有効な出力すべてへ同時に流すため、同じ音が二重に鳴る | `outputs.py` |
| Pi は送る側（a2dp-source）だけにする | 受け側を有効にすると、受信音声を DAC へ流す bluealsa-aplay が MPD と出力を奪い合う | `install.sh` |
| 「登録済み」を `Paired` ではなく `Paired`・`Bonded`・`Trusted` のどれかで判定する | チップの復旧後、Pi の機器はすべてリンクキーの無い `Paired: no` / `Trusted: yes` になった（7.4 節）。`Paired` で分けるとすべて「近くの機器」に並び、削除ボタンが出なかった。EAH-AZ100 を新品に交換したとき、同じ名前が 2 つ並んで古い方を消せなかった | `BluetoothDevice.registered` |
| 未登録の機器は、A2DP Sink の UUID が無くても種別が Audio/Video なら一覧に出す | 探索の応答に UUID を載せない機器がある。UUID だけで絞ると Technics EAH-AZ100 が一覧に出ず、ペアリングできなかった | `_is_audio_video_class` |
| 止まった Bluetooth チップはドライバの付け直しで復旧する | 再生中にチップが `hardware error` で止まると HCI Reset に応答せず、電源の入れ直しでは戻らなかった。ファームウェアを読み込み直す必要がある | `scripts/kotone-bluetooth-recover` |
| Bluetooth は bluetoothctl を使わず D-Bus を直接使う | 対話前提の作りで出力の解析が不安定だった（エージェント登録の取りこぼし） | `bluetooth.py` |
| Bluetooth ではウォームアップをしない | A2DP では不要で、曲頭へのシークが原因で鳴り始めの数秒が途切れた | `_start_with_warmup` |
| Bluetooth へ送る形式を、接続中のレートに固定する | bluez-alsa のプラグインは、求められたレートが違うと接続を設定し直す。NW-ZX300 はこれを拒否し（AVDTP OPEN を Bad State で拒否）、接続の表示を残したまま音が出なくなった | `_match_bluetooth_stream` |
| 再生できなかった理由を画面に出し、始まらなかったときはシークしない | MPD は出力を開けないと黙って一時停止するだけ。しかもシークするとエラーが消える | `describe_mpd_error`、`_did_not_start` |
| 接続中のコーデック名を表示する | 何のコーデックで繋がっているか、機器側で分からない機種が多い | `NowPlaying.svelte` |
| MPD に接続するたびに、出力が 1 つも有効でなければ、最後に使っていた出力を KOTONE が有効にする（`mpd.conf` の `enabled "no"` は外さない） | MPD は再起動すると `enabled "no"` の出力を有効に戻さない（7.4 節）。既定の PCM 変換で聴いていると、MPD や Pi を再起動するたびに鳴らなくなっていた。`enabled "no"` を外すと、状態ファイルの無い初回の起動で同じ機器を指す 2 つの USB 出力が両方有効になる | `restore_if_none` |
| DSD の PCM 変換は、同じ USB DAC を指す 2 つ目の出力（`dsd2pcm` フィルタ付き）で行い、切り替えは出力の有効／無効で行う | 出力側の形式指定で PCM にすると変換が音量より後ろになり、音量が効かない。デコーダを替える方法（dsf / dsdiff のデコーダを無効にして FFmpeg で読む）は音量が効くが、MPD の再起動が要り、KOTONE には root の権限が無い。出力の切り替えなら実行時にできる（7.4 節） | `outputs.py`、`config/mpd.conf.template` |
| ネイティブと DoP の切り替えは、出力属性 `dop` を `outputset` で変える | `mpd.conf` の書き換えと MPD の再起動が要らない。次に出力を開いたときから効くことを実測した | `OutputController.apply_dsd_mode` |
| DAC へ送っている形式は、MPD の `audio` ではなく ALSA の hw_params から決める | MPD の `audio` は DoP でもネイティブでも `dsd64:2` で、DAC へ何が届いているかは分からない | `read_alsa_hw_params`、`describe_output_format` |

### ライブラリ・画面

| 判断 | 理由 | 根拠 |
|---|---|---|
| 読み仮名は fugashi + unidic-lite で作り、手で直せるようにする | 精度を優先する。人名や固有名詞は形態素解析では決まらない（例: 「中島愛」） | `text/reading.py`、`ArtistEditor.svelte` |
| アーティスト一覧には、曲を持つアーティストだけを出す | ALBUMARTIST タグだけに出てくる名前が「0 曲」として並び、探しにくくなる。タグを直したあとの行き場の無い名前も再スキャンを待たずに消える | `repository.py` |
| イニシャルサーチは絞り込みではなく頭出しにする | 「か」を選んでも、すぐ上の「お」へ短いスクロールで届く | `stores.svelte.js` |
| イニシャルサーチの既定はアーティスト名 | ウォークマンの頭出しに倣う | `settings.py` |
| タブの「ライブラリ」で絞り込みを解除し、再生中のアルバムの位置へ | 解除のたびにシートを開くのは手間。先頭へ飛ぶと現在地を見失う | `TabBar.svelte` |
| 「最近追加」の起点を初回スキャンの直後に置く | そうしないとライブラリ全体が「最近追加」になる | `stats.py` |
| 表示形式をライブラリとダイレクトサーチで共有する | 行き来したときに見た目が変わって戸惑う | `AlbumLayoutToggle.svelte` |
| 曲名の全文表示は、どこをタップしても閉じる | 読むだけの画面なので、閉じるボタンを探させない（片手操作で左上の ✕ まで指を動かすのが手間、という要望による） | `NowPlaying.svelte` |
| 削除の確認は `window.confirm` ではなくアプリ内のダイアログ | iOS Safari などでは `window.confirm` が出ないことがある | `PlaylistsView.svelte` |
| 並べ替えは Pointer Events、つまみからだけ掴む | HTML5 の draggable はタッチで動かない。行のどこでも掴めると指でスクロールできない | `lib/reorder.js` |
| 曲一覧の各行は、曲ではなく位置で区別する | プレイリストには同じ曲が入りうる。曲で区別すると描画が止まり「読み込み中」のままになった | `TrackList.svelte` |
| アルバムアートはクロップせず、拡大もしない。PNG で 3 階層を事前生成する | 原盤の比率を保ち、リサイズ以外の劣化を足さない。配信時に計算しない | `library/artwork.py` |
| フォルダ画像の差し替えは、画像の中身ではなく名前・サイズ・更新日時・ctime で検出する | スキャンのたびに全アルバムの画像（PNG で数十 MB のものもある）を読むと遅い。Windows のコピーは更新日時を元のまま残すが、ctime は Pi 側で置き換えた時刻になるので見逃さない。誤検出しても、ハッシュが同じなら作り直さない | `library/scanner.py`、`library/artwork.py` |
| `index.html` は `Cache-Control: no-cache` で配る | 読み込む JS / CSS のファイル名を持つため。付けないとホーム画面のウェブアプリが古い `index.html` をキャッシュから開き続け、更新が画面に出ない | `main.py` |
| ウェブアプリのステータスバーは `black-translucent` ではなく `default` | 内容をステータスバーの下に潜らせると、iOS 26 ではその部分にぼかしが重なる（実機で観測）。`ScanBanner` などの `top: 0` の帯も潜らずに済む | `index.html` |
| 再生中画面の背景は、small のアートワークを CSS でぼかして作る | ぼかしと色の合成は端末の描画で済み、Pi は既存の small 画像を配るだけで負荷が増えない。強くぼかすので解像度は要らない。ぼかしの値は動かさず、静止画を 1 回ぼかすだけにして端末の負荷も抑える。背景を `z-index: -1` で最背面に置くため、`.app` に `isolation: isolate` を付けて body の背景の下に潜らないようにした | `NowPlaying.svelte`、`App.svelte` |

### 信頼性

| 判断 | 理由 | 根拠 |
|---|---|---|
| 終わったスレッドの SQLite 接続を閉じる | 閉じずに積み上がり、504 本に達して Too many open files で画面も開けなくなった | `db/database.py` |
| `LimitNOFILE=8192` | 既定の 1024 では、アートワークの配信が重なると届きうる。届くと画面の配信まで落ちる | `systemd/kotone.service` |
| keep-alive を 75 秒にし、届かなかった要求を 1 度だけ送り直す | 5 秒で接続を閉じており、ブラウザの送信と重なると "Load failed" が出た | `__main__.py`、`api.js` |
| 音楽用ドライブを見張り、自動で付け直し、読めない間はスキャンで曲を消さない | USB の過電流で SSD が外れ、別の名前で戻ったのにマウントが古いまま残り、どの曲も読めなくなった。その状態でスキャンすると全曲が消える作りだった | `storage.py`、`scripts/kotone-storage-recover`、`library/scanner.py` |
| 自動復旧は健全なマウントを決して外さない | 試験で、同じ ID の別デバイスを手がかりに健全なマウントを外してしまったため | `scripts/kotone-storage-recover` |
