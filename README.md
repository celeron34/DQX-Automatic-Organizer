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

`IDs.json` のサーバー設定に `"force_ids": [2, 3]` のように兵団IDを指定します。
`0` は全兵団枠、`[]` は自動募集なしです。初期設定は `[]` です。
起動後に公式時刻表をスクレイピングし、対象兵団の30分より先の開催予定からパーティイベントを自動生成します。
イベントには開催日時・兵団ID・Bot設定のロール編成を取り込み、同じ開催枠を重複生成しません。
時刻表は定期的に再取得します。設定変更後は `/f-fetch` で再読み込みしてください。

- `/f-forces`：兵団ID・次回開催時刻・自動募集の選択状態を表示。
- `/f-force force_id:2 enabled:true`：旧設定形式向けに、その兵団の自動募集を追加。
- `/f-force force_id:2 enabled:false`：旧設定形式向けに、今後の自動募集を解除。進行中イベントは保持。
- `force_ids` がある場合は設定ファイルを優先し、`/f-force` による変更は受け付けません。省略した旧設定では `schedules.json` を引き続き使用します。
- 複数の兵団を追加できます。通常兵団はその兵団の通常開催枠、全兵団は全兵団枠を対象にします。
- `/f-timetable`：時刻表を再取得し、予定を更新。
- `/f-formation title:防衛軍周回 starts_at:2026-12-05 21:00`：名前と開催日時を指定して手動イベントを作成・保存。兵団IDの引数はありません。
- `/f-events`：イベントID・開催日時・終了日時・投稿先・編成・状態を一覧表示。`page` でページ指定、`include_finished:true` で終了・取消済みも表示。
- `/f-event-edit event_id:1234abcd title:新しい名前`：募集開始前のイベントの指定した項目だけを編集・保存。
- `/f-event-role event_id:1234abcd role:@編成ロール count:2`：募集開始前のイベントのロール人数を変更。`count:0` で除外（最低1ロール必要）。
- `/f-event-cancel event_id:1234abcd`：予定または進行中イベントを取消。募集投稿を取消表示にして操作ボタンを外し、その後の処理を停止。
- `/f-fetch`：イベントを保持したままサーバー設定を再取得。
- `/f-restart`：進行中の全イベントが終了してから再起動。
- `/f-stop`：パーティBotを停止。
- `/role-settings`：ロール管理Botが自分の設定メッセージを作成・更新。

スケジュール操作・履歴取得・停止にはサーバー管理権限、`/role-settings` にはロール管理権限が必要です。
イベントの操作は対象サーバー内だけに適用されます。編集・取消には `/f-events` に表示される8桁のID（または完全なID）を指定します。
取消済みの自動イベントは、同じ開催枠を時刻表更新で再生成しません。時刻判定は日本時間です。

`/f-formation` の必須引数は `title`（イベント名）と `starts_at`（`YYYY-MM-DD HH:MM` 形式の日本時間）です。
現在より未来の開催日時を指定してください。任意引数は次のとおりです。

| 引数 | 内容 | 省略時 |
|---|---|---|
| `recruitment_text` | 募集文（1500文字以内、`{hour}`・`{count}` の置換可） | Bot設定の募集文・画像、なければ標準文 |
| `channel` | 同じサーバーの投稿先テキストチャンネル | Bot設定の募集先 |
| `ends_at` | 終了日時（`YYYY-MM-DD HH:MM`、開始より後） | 開始1時間後 |

独自の募集文を指定すると、その募集文を使用し、Bot設定の募集文・画像は投稿しません。
`/f-event-edit` も同じ引数に対応します。募集文と終了日時は `-` を指定すると省略時の設定へ戻せます。
初期のロール編成は `raidRoles` をイベントごとにコピーします。`/f-event-role` で変更しても他のイベントやBot設定には影響しません。
Bot設定にないロールも指定でき、その場合は絵文字の代わりにロール名を表示します。
手動作成イベントは兵団の自動募集設定に関係なく進行し、時刻表更新でも保持されます。
開催30分前を過ぎて作成すると、次の定期処理で募集が始まり、すでに時刻を過ぎたリマインドや編成も順に実行します。
自動イベントの編集も可能です。元の開催枠との対応を保持し、時刻表更新で重複生成しません。

イベントは `--data-dir` 内の `events.json` に自動保存します。`--events` で保存先を変更できます。
イベント設定・処理済み段階・募集メッセージ・参加者・編成済みパーティ・参加申請を保存し、再起動後に既存の投稿と操作ボタンを復元します。
保存ファイルも別環境へ引き継いでください。Discord上の投稿やロールが削除されている場合は停止状態で復元し、`/f-events` に理由を表示します。
強制終了などで投稿処理の途中だった場合も、重複投稿を防ぐため自動再実行せず停止します。取消後、必要なイベントを作り直してください。
終了日時を過ぎているイベントは、再起動時に終了扱いにし、過去の募集を投稿しません。

募集開始は30分前、リマインドは15分前、編成は10分前、終了は指定日時（既定は開催1時間後）です。
タイマーが遅れても未処理の段階を追いかけます。途中送信に失敗した段階は重複投稿を防ぐため
自動再実行せず、開発チャンネルに通知し、そのイベントの終了時刻まで保持します。

## テスト

```sh
python -m unittest discover -s tests -t . -v
```

実際のPycord UIとDiscord通信のモックを使用します。Botの起動、トークン、外部接続は不要です。
旧 `partyEvent.py` と `SlashCommands.py` は未コミット変更も含めて `History/legacy_*.py` に退避し、
起動経路から参照しません。
