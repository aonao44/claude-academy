# claude-academy

Claude 認定試験 **CCAR-F（Claude Certified Architect – Foundations）** の受験準備リポジトリ。
ユーザーが試験問題を解き、Claude が解説・記録・図解・練習用コードで支える。コードは「試験の題材を手で動かす教材」で、プロダクトではない。

## フォルダ地図

| 場所 | 中身 | 触り方 |
|---|---|---|
| `学習/` | `CCAR-F とは.md`（試験の仕組み・範囲）・`学習プラン.md`（順番）・`教材.md`（教材カタログ） | 事実の一次参照は `資料/` の公式 Exam Guide。ここは要約 |
| `記録/` | `回答履歴.md`・`一問一答.md`・`英語一問一答.md`・`英語メモ.md` | 回答のたびに追記する。スコアは必ず `回答履歴.md` から数える（記憶から数えると狂う） |
| `資料/` | 公式 Exam Guide（v1.0・v1.2・v1.2日本語版）・非公式 PDF 2本 | 第三者の著作物なので git 管理外。読むだけ |
| `問題集/` | 第三者の練習問題（入手先ごとのサブフォルダ） | git 管理外。読むだけ |
| `_zukai/` | 図解 HTML（`NN_名前.html`）。一覧は `_zukai/README.md` | 追加したら README に1行足す |
| `app/` | 試験シナリオを再現する Python の練習用コード。構成と実行方法は `app/README.md` | コマンドは `app/` から実行 |
| `video/` | 解説動画の素材（whiteboard-anime-harness） | — |
| `PRIVATE.md` | 個人情報・入社予定先の情報 | git 管理外。中身を他のファイル・コミット・外部サービスに書き写さない |

公式 Exam Guide の版が複数あるので、範囲の根拠を書くときは版も書く（v1.2 で範囲が増えた。差分は `学習/CCAR-F とは.md` §7.1）。

## コマンド

```bash
python3 app/flashcards/build.py   # 記録/*一問一答.md から単語カードを作り直す。md を直したら必ず実行
```

`app/` のデモの起動方法と依存は `app/README.md` にある。API キーは `.env.local`（読まない・出力しない）。

## If X then Y

- If 問題の正誤が出た → then `記録/回答履歴.md` に追記してから解説する。スコアの根拠はこのファイルだけに置くため
- If 非公式資料（`CCAR-F.pdf`・`guide_ja.pdf`・`問題集/`）の内容を書く → then 【非公式】などの印を付けて公式と区別する。試験範囲を決めているのは公式 Exam Guide だけだから
- If ファイルを動かす・名前を変える → then `grep -rn` で参照を探して直す。`app/flashcards/build.py` と各 README がパスを直書きしている
- If 第三者の資料を新しく置く → then `.gitignore` に入っているか `git check-ignore` で確かめる。再配布できないため

## タスク管理

beads（`bd`）を使う。手順はセッション開始時に hook が流す `bd prime`（`.beads/PRIME.md`）に従う。長期の記憶は auto-memory に置き、`bd remember` は使わない。
コミット・push はユーザーに頼まれたときだけ。
