# ローカル開発環境への導入

`setup.py`で、ワークスペースからKANATAの規約とCodex用Skillを参照できるようにします。
元の資料をコピーする代わりに、資料の場所を指すシンボリックリンクを作ります。

GitHubのレビュー用に各リポジトリへ規約を配置する場合は、[レビュー規約の配布手順](REVIEW_RULES.md)を使います。

## 準備

LinuxとPython 3.10以上を使います。通常の開発環境はUbuntu 24.04・Python 3.12です。
追加のPythonパッケージや、ROS 2のインストールは不要です。

既存のワークスペースに`src/`を用意し、`kanata_workflow`を配置してください。
以下は`~/kanata_ws/kanata_workflow`に置いた場合の例です。

ROS 2のリポジトリは、行う作業と依存関係に合わせて用意します。
common単独、common＋core、common＋operation、3つすべての配置に対応します。
ここでのcommon・core・operationは、`kanata_common`・`kanata_core`・`kanata_operation`です。

このセットアップだけを行う場合は、`src/`が空でも構いません。
候補一覧にあるリポジトリを自動で取得したり、すべての配置を必須にしたりしません。

## 導入する

1. リポジトリのルートへ移動し、作成予定のリンクを確認します。この段階では書き込みません。

   ```bash
   cd ~/kanata_ws/kanata_workflow
   python3 scripts/setup.py --workspace ~/kanata_ws
   ```

2. 表示された内容を確認してから、リンクを作ります。

   ```bash
   python3 scripts/setup.py --workspace ~/kanata_ws --apply
   ```

3. リンクの配置を確認します。この検査も書き込みません。

   ```bash
   python3 scripts/setup.py --workspace ~/kanata_ws --check
   ```

`--apply`と`--check`は同時に指定できません。
同じリンクがすでにあれば、そのまま使います。繰り返し実行しても作り直しません。

`AGENTS.md`と各Skillへのリンクを作ります。対象のSkillは[作業メニュー](../AGENTS.md#作業メニュー)で確認できます。

| 配置先（ワークスペース基準） | 参照先 |
| --- | --- |
| `AGENTS.md` | `kanata_workflow/AGENTS.md` |
| `.agents/skills/kanata-<作業名>` | `kanata_workflow/skills/kanata-<作業名>` |

`kanata_workflow`は別の場所に置くこともできます。その場合は、そこにある`setup.py`を実行してください。
リンク作成後にリポジトリを移動すると、リンクが切れることがあります。

## 結果の見方

- `[PRESENT]`は、候補の場所にディレクトリと`.git`があることを表します。
- `[NOT PLACED] ... (optional)`は未配置の候補です。警告や検査失敗にはしません。
- `WARNING`は、配置先がファイルになっている場合や、配置済みのディレクトリに`.git`がない場合などの注意です。
  内容を確認してください。この案内だけで、ビルドやGitの状態を検査したことにはなりません。
- 既存の`AGENTS.md`やSkillと衝突する場合は、上書きせずに停止します。
  `AGENTS.override.md`がある場合や、候補一覧が読めない・形式が不正な場合も停止します。

`--check`は、必要なリンクがそろっていれば終了コード0、リンクが不足している場合や停止条件に該当する場合は1を返します。
配置していない候補リポジトリの数は、この判定に影響しません。

## AIが使えるか確認する

Codexでワークスペース（例：`~/kanata_ws`）を開き、新しい会話で[導入確認用の依頼文](../BOOTSTRAP_PROMPT.md)を使ってください。
子リポジトリだけを開いた場合、ワークスペース側の入口やSkillが自動で読まれるとは限りません。

このスクリプトが確認するのはファイルとリンクの配置です。AIによる規約の読み込みやSkillの実行までは検査しません。
他のAIを使う場合は、そのツールでの読み込ませ方を確認してください。

配置方法は、OpenAI公式の[AGENTS.md](https://learn.chatgpt.com/docs/agent-configuration/agents-md)と[Skill](https://learn.chatgpt.com/docs/build-skills)の説明を参照しています。

## タスクの作成前に確認する

`task.py plan` は、タスクに含めるリポジトリ、開始コミット、作成予定のパスを確認します。
Python の標準ライブラリと Git CLI を使います。既存の変更を残し、ファイルや worktree を作成しません。
`setup.py` の実行や、リモートへの接続も行いません。

Linux の `/proc/self/fd`、Python 3.10 以上、Git 2.36.0 以上が必要です。
Git の下限は、[worktree の登録を NUL 区切りで列挙する機能](https://git-scm.com/docs/git-worktree/2.36.0)
（`git worktree list --porcelain -z`）を使うためです。動作確認した版は Python 3.12.3・Git 2.43.0、2.56.0 です。

1. `kanata_workflow` のルートで、タスクIDと編集対象を指定します。
   次の例では `kanata_core` を編集し、`kanata_common` を参照します。

   ```bash
   python3 scripts/task.py plan --id core-001 \
       --edit kanata_core --depend kanata_common \
       --require-path kanata_core:control/kanata_motion_manager/package.xml
   ```

   この例では、指定した `package.xml` が手元にしかない場合は `BLOCKED` になります。
   既存ファイルを前提にしない新規開発では `--require-path` を省略できます。

   複数のリポジトリを編集する場合は `--edit` を繰り返します。

   ```bash
   python3 scripts/task.py plan --id add-posture-command \
       --edit kanata_common --edit kanata_core --edit kanata_operation
   ```

2. 元のブランチと HEAD、開始予定の参照と SHA、未コミットの変更をリポジトリごとに確認します。
   開始予定は [候補一覧](../config/repositories.json) の `development_branch` に対応する
   ローカルの `refs/remotes/origin/main` です。元の HEAD やローカルの main で代用しません。
   この追跡参照が直接コミットを指し、そのコミットがローカルにあることを確認します。
   fetch は行いません。リモートの最新状態や、どのブランチから取得したかという履歴までは保証しません。
3. 最終判定とメッセージを確認します。計画でパスの予約は行いません。

   | 最終判定 | 終了コード | 確認すること |
   | --- | --- | --- |
   | OK | 0 | 開始予定の SHA と配置先を確認します。 |
   | WARN | 0 | 元の作業場所だけにある変更などがタスクに必要か確認します。 |
   | BLOCKED | 1 | 表示された原因を解消してから再検査します。 |

   構文の誤りや必須引数の不足は終了コード 2 です。`--id`、`--workspace`、`--tasks-root` は各1回までです。
   `--json` を付けると標準出力に UTF-8 の JSON だけを出します。ファイルには保存しません。
   引数や Git の参照名などを UTF-8 で扱えない場合は `invalid_encoding` で停止します。
   `schema_version` は 1 です。`can_create` は OK・WARN で true、`remote_verified` は常に false です。
   `repositories` の `head_sha` と `start_sha` には完全な SHA を入れます。開始コミットや必須ファイルを
   確認できない場合や、開始情報が検査中に無効になった場合は `start_sha` が null になります。
   `warnings` と `errors` は `code`、`message`、`repository` を持ち、計画全体の問題では `repository` は null です。

### 対象と配置先を選ぶ

- `--id` は英小文字で始め、英小文字と数字のまとまりをハイフンで区切ります。Issue 番号は任意です。
- `--edit`（編集対象）は1件以上、`--depend`（参照対象）は任意で複数指定できます。
  `kanata_workflow` は規約・Skill の参照用に自動で加わります。参照用という役割は書き込み権限を制限しません。
  未指定の ROS 2 リポジトリは未配置でも構いません。
- `--require-path` は選んだリポジトリ名と、ルートからの相対ファイルパスを `:` でつなぎ、必要な数だけ指定します。
  重複する指定は1件にまとめます。開始コミットでパスと種類を照合し、通常ファイルの内容を格納する
  Git オブジェクト（blob）をローカルで最後まで読み取ります。内容は表示しません。
  元の作業場所だけにあるファイルやリンクでは通りません。
  これから作るファイルには指定不要です。
- 既定ではスクリプトの実体がある `kanata_workflow` と同じ親の `kanata_ws` を元のワークスペース、
  `kanata_tasks` をタスクの親とします。`--workspace` と `--tasks-root` で個別に変更できます。
  相対パスは実行場所が基準です。リンクを含まない場所を指定してください。
  元のワークスペースには指定した経路で到達できる必要があります。途中に未作成のディレクトリを含む
  `missing/../kanata_ws` は使えません。

従来の配置で `kanata_ws` の中に `kanata_workflow` がある場合は、両方の場所を指定できます。

```bash
python3 ~/kanata_ws/kanata_workflow/scripts/task.py plan --id core-001 \
    --workspace ~/kanata_ws --tasks-root ~/kanata_tasks --edit kanata_core
```

作成予定の配置例です。各 worktree は開始 SHA に固定し、ブランチに属さない状態（detached HEAD）で始める想定です。

```text
kanata_tasks/core-001/
├── kanata_workflow/                 workflow
└── kanata_ws/src/
    ├── kanata_core/                 edit
    └── kanata_common/               dependency
```

### 検査の範囲

既存の配置先や、選択したリポジトリの worktree 登録と重なる場所は再利用できません。
共通管理領域の登録と Git の一覧が一致しない場合も停止します。
作成先に最も近い既存の親の書き込み・探索権限と、未作成部分の各名前のバイト数を検査します。
試し書きや予約は行わないため、将来の作成成功は保証しません。

Git の取得先は URL 書き換え後の `origin` を GitHub の HTTPS・SSH 形式で照合します。
`kanata_workflow` の所有者は候補一覧に共通する GitHub 所有者を使います。
システム・ユーザー・リポジトリ・worktree の設定を参照します。`GIT_CONFIG_SYSTEM` と
`GIT_CONFIG_GLOBAL` による設定ファイルの指定も反映します。環境変数でコマンド単位の設定を追加している場合は、
取得先の誤認を避けるため `unsupported_git_config` で停止します。

### 読み取り専用で確認できること

- Git コマンドごとに30秒で打ち切ります。時間切れは `git_timeout` で停止し、再試行しません。
- Git の任意の更新を抑え、検査開始時に開いた index を最終照合まで固定します。
  分割 index は読むだけで更新時刻が変わる場合があり、`sharedindex.*` が残っていれば `split_index` で停止します。
- sparse index は一覧取得でも tree オブジェクトを作成・更新することがあります。
  `index.sparse` が有効な場合と、設定を無効にしても index に
  [必須拡張 `sdir`](https://git-scm.com/docs/gitformat-index#_sparse_directory_entries)
  が残る場合は、一覧取得前に `sparse_index` で停止します。index の形式は v2〜v4 が対象です。
  通常の index を使う sparse-checkout は検査できます。
- 自動取得を避けるため、`extensions.partialClone` が有効な場合、`remote.*.promisor` に一度でも
  有効な値がある場合、または `remote.*.partialclonefilter` が空文字を含めて設定されている場合は
  `partial_clone` で停止します。`promisor=false` だけなら停止しません。

### 未ステージの変更の見方

作業ファイルの結果は各ファイルを確認した時点のものです。JSON の `changes.unstaged` は、
変更を確認した場合に `true`、変更がなく検査を終えた場合に `false` です。
一部が未確認で、他に変更を確認できなかった場合は `WARN` とし、「未確認」または `null` と表示します。

- `git add -N` の追加予定ファイルは空でも未ステージの追加です。
  [Git 2.36 の diff-index のオプション](https://git-scm.com/docs/git-diff-index/2.36.0#Documentation/git-diff-index.txt---ita-invisible-in-index)
  で、実際にステージした変更と区別します。
- 追跡ファイルは変換前のバイト列から求めた blob ID と index を比較します。
  外部の clean・process フィルターは起動しません。内容に差があり、比較に外部フィルターが必要な場合は
  `external_filter` で停止します。削除や種類変更は内容の変換が不要なため `WARN` です。
  未指定の属性と `filter=unspecified` を区別します。属性値の `set`・`unset` と同名のドライバーを
  区別できない場合は、安全のため停止することがあります。
- `working-tree-encoding` が指定されたファイルは、生のバイト列が一致しても文字コード変換後の内容は未確認です。
  改行変換などにより、`git status` では表示されない差を警告することもあります。
- `assume-unchanged` または `skip-worktree` が付いたファイルは比較せず、フラグごとに警告します。
- サブモジュールは配置先の消失、ファイルやリンクへの置換、ローカル HEAD と親の index の参照先の違いを確認します。
  空ディレクトリなど、未初期化の可能性があり HEAD を確認できない場合は `submodule_head` で未確認とします。
  消失の原因や初期化の履歴は判定できません。初期化・更新や内部の作業ファイルの検査は行いません。

### 最終照合と保証範囲

複数の plan を同時に実行できます。全対象の検査後、配置先の競合と worktree 登録の完全性を再確認します。
候補一覧の開発ブランチと選択先、各リポジトリの HEAD・参照・取得先・設定、index の識別情報と変更時刻、
比較に使ったフィルター・文字コード属性を再照合します。開始コミットと指定した必須ファイルの blob も再読込します。
入力の変化や読込失敗を検出すると停止し、古い開始情報を無効にします。

成功は検査時点で計画が成立したことを示します。作業ファイルの継続監視、全ファイルの二重走査、
配置先の予約やロックは行いません。検査中に変わって元に戻った状態や、照合後の変更は検出できないため、
実際の作成時にも再検査が必要です。

## 自動テスト

リポジトリのルートで実行します。Pythonの標準ライブラリだけを使い、一時フォルダで検証します。

```bash
python3 -B tests/test_setup.py -v
python3 -B tests/test_parallel_worktrees.py -v
python3 -B tests/test_task_plan.py -v
```

配置の組み合わせ、既存ファイルの保護、繰り返し実行、途中で失敗した場合の後片付けを確認します。
worktree とタスク計画のテストには Git CLI も必要です。一時リポジトリで開始 SHA、衝突検出、実行前後の状態を確認します。
GitHub Actionsの`local-setup`でも同じテストを実行します。実際のワークスペースへの導入や、AIの起動は行いません。
