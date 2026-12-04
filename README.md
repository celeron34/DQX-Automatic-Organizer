# DQX Automatic Organizer

防衛軍の予定に合わせて募集・編成するパーティBotと、ロール管理専用Botです。
それぞれ別のDiscordアプリケーション・トークンで起動します。

## 構成

```text
src/
├─ party_bot/
│  ├─ main.py                 # 起動と各機能の接続
│  ├─ commands.py             # パーティ・スケジュールのコマンド
│  ├─ guild.py                # サーバー設定、イベント一覧
│  ├─ scheduler.py            # 予定の更新とイベント進行
│  ├─ events/
│  │  ├─ definition.py        # イベント設定と独立した実行状態
│  │  └─ party_event.py       # 募集・編成・開始・終了
│  ├─ parties/
│  │  ├─ models.py            # パーティ・参加者
│  │  ├─ formation.py         # 編成アルゴリズム
│  │  └─ factory.py           # 編成結果からパーティを作成
│  ├─ services/
│  │  ├─ defense_schedule.py  # 兵団・開催時刻の取得
│  │  └─ settings.py          # 自動募集する兵団の保存
│  ├─ ui/
│  │  ├─ views.py             # 募集・参加承認・パーティ操作
│  │  └─ reactions.py         # 所有イベントへの振り分け
│  └─ support_utils.py
└─ role_bot/
   ├─ main.py                 # 別Botとして起動
   ├─ commands.py             # ロール設定メッセージの管理
   └─ views.py                # ロール付与・解除UI
tests/
├─ party_bot/
└─ role_bot/
```

イベントは固有IDを持ち、同じ開催日時・パーティ番号でも状態を共有しません。
予定更新・サーバー設定再取得は進行中イベントを保持します。
イベント内の操作はロックで直列化し、異なるイベントは並行して処理します。
1件のイベントの失敗でほかのイベントは停止しません。

## セットアップと起動

Python 3.11以上とChromeを用意し、リポジトリ直下で実行します。

```sh
python -m pip install -e .
```

`examples/IDs.example.json` を参考に `IDs.json` を用意してください。
既存の `IDs.json`（サーバー情報の配列）は引き続き使用できます。
`channels.command` と `settingRoles` はロール管理Botが使用します。
パーティBotはロールを参照し、付与・解除は行いません。

募集ログは `channels.recruit-log`、参加リアクションは `emojis.recruiting`、
ライトパーティの絵文字は `emojis.liteparty` で設定します。
旧キー `recluit-log`、`recluting`、`lightparty` も読み込めます。両方ある場合は新キーを優先します。

別々のトークンファイルを用意します。

```json
{"token": "YOUR_BOT_TOKEN"}
```

- `token.json`：パーティBot
- `role_token.json`：ロール管理Bot

両BotのServer Members Intent、パーティBotのMessage Content Intentを有効にしてください。
ロール管理Botにはロール管理権限を与え、Botのロールを管理対象ロールより上に配置します。
パーティBotには投稿、リアクション管理、公開スレッドの作成・管理権限が必要です。

別々のプロセスで起動します。

```sh
python -m party_bot --config IDs.json --token-file token.json
python -m role_bot --config IDs.json --token-file role_token.json
```

Chrome・ChromeDriverのパスは省略できます。明示する場合は位置引数で指定します。

```sh
python -m party_bot "C:/path/to/chrome.exe" "C:/path/to/chromedriver.exe"
```

従来の `python main.py ...` もパーティBotの起動入口として残しています。
相対パスは起動時の作業ディレクトリを基準にします。
募集文・画像は `guilds/<サーバーID>/recruitingMessage/`、履歴は `reactionLog/` を使用します。
旧フォルダー `recluitingMessage/` も、新フォルダーがない場合に読み込みます。
募集文・画像は `1.txt`、`1-1.png`、`2.md`、`2.png` のように番号を付けます。
テキストの `{hour}` は開催時刻、`{count}` は募集人数に置き換わります。
募集文がない場合は標準文を使用します。データの基準は `--data-dir`、
兵団選択の保存先は `--selections` で変更できます。

## 兵団の選択

- `/f-forces`：兵団ID・次回開催時刻・自動募集の選択状態を表示。
- `/f-force force_id:2 enabled:true`：その兵団の自動募集を追加。
- `/f-force force_id:2 enabled:false`：今後の自動募集を解除。進行中イベントは保持。
- `force_id:0` は全兵団です。初期状態はすべて無効です。自動募集する兵団を明示的に追加してください。
- 複数の兵団を追加できます。通常兵団はその兵団の通常開催枠、全兵団は全兵団枠を対象にします。
- `/f-timetable`：時刻表を再取得し、予定を更新。
- `/f-formation force_id:2`：指定兵団の動作テストを31分後に追加。
- `/f-fetch`：イベントを保持したままサーバー設定を再取得。
- `/f-restart`：進行中の全イベントが終了してから再起動。
- `/f-stop`：パーティBotを停止。
- `/role-settings`：ロール管理Botが自分の設定メッセージを作成・更新。

スケジュール操作・履歴取得・停止にはサーバー管理権限、`/role-settings` にはロール管理権限が必要です。
兵団の選択は `schedules.json` に保存します。イベントの参加状態はメモリ上に保持するため、
プロセスを強制終了すると復元されません。時刻判定は日本時間です。

募集開始は30分前、リマインドは15分前、編成は10分前、終了は開催1時間後です。
タイマーが遅れても未処理の段階を追いかけます。途中送信に失敗した段階は重複投稿を防ぐため
自動再実行せず、開発チャンネルに通知し、そのイベントの終了時刻まで保持します。

## テスト

```sh
python -m unittest discover -s tests -t . -v
```

実際のPycord UIとDiscord通信のモックを使用します。Botの起動、トークン、外部接続は不要です。
旧 `partyEvent.py` と `SlashCommands.py` は未コミット変更も含めて `History/legacy_*.py` に退避し、
起動経路から参照しません。
