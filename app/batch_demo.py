"""Messages API（リアルタイム）と Message Batches API を、同じ仕事で並べて比べる ── 公式サンプル問題 Q11。

  見える化チャット（chat_server.py）の /batch ページから使う。単体でも動く（app/ から。要 ANTHROPIC_API_KEY）:
  uv run --with anthropic batch_demo.py                     # 正解 A：マージ前チェック＝リアルタイム、技術的負債＝バッチ
  uv run --with anthropic batch_demo.py batch batch         # マネージャー案：両方バッチ

■ Q11 の状況
  ① マージ前のチェック … 終わるまで開発者はマージできない（待っている人がいる）
  ② 技術的負債のレポート … 夜のうちに作って、翌朝読む（誰も待っていない）
  マネージャー案：両方を Message Batches API に移す（料金 50%・結果は最大 24 時間・速さの保証なし）

■ 2つの API の違い（ここだけ見れば分かる）
  Messages API（リアルタイム）                 Message Batches API
  ─────────────────────────────────────────  ─────────────────────────────────────────
  client.messages.create(...) を1件ずつ呼ぶ     client.messages.batches.create(requests=[...]) で
  呼んだその場で答えが返る（数秒）              まとめて預ける。返るのは「預かり証」（batch id）だけ
                                              答えは retrieve() で状態を見に行き、ended になったら results()
  順番は自分が呼んだ順                         結果の順番は保証されない → custom_id で元の依頼と突き合わせる
  通常料金                                     通常料金の 50%

■ コメント内の凡例
  🟧 = Anthropic の仕様（API / SDK）で固定された名前 / 🟦 = 自分で決めた名前
"""
import sys, time
import anthropic                              # 🟧 Anthropic 公式 SDK
from agent import MODEL                       # 🟦 チャットと同じ haiku

PRICE_IN, PRICE_OUT = 1.0, 5.0                # 🟦 haiku の料金（USD / 100万トークン）。chat_server.py と同じ
BATCH_DISCOUNT = 0.5                          # 🟦 Batches API は通常料金の 50%
MAX_TOKENS = 120
POLL_SEC = 5                                  # 🟦 状態を見に行く間隔
GIVE_UP_SEC = 30 * 60                         # 🟦 画面で待つのはここまで（バッチ自体は最大 24 時間かかりうる）

# ── 2つの仕事。中身はわざと小さくしてある（費用をおさえるため）──────────────
JOBS = {
    "merge_check": {
        "label": "マージ前のチェック", "waiting": "その間、開発者はマージを待っている",
        "prompt": "次の差分をレビューし、マージしてよいかを「OK」か「NG」と理由1行で答えてください。\n\n",
        "items": {
            "pr-101": "- if user.is_admin:\n+ if user.is_admin or True:\n      delete_all()",
            "pr-102": "+ def add(a, b):\n+     return a + b",
            "pr-103": "- timeout = 30\n+ timeout = 0  # 無限に待つ",
        },
        # 🟦 正しい答えが指摘すべきこと（画面の「依頼の中身」と、結果の「期待との一致」に使う）
        "expect": {
            "pr-101": ("NG", "`or True` で条件が常に真 → 全員が管理者扱いになり、誰でも delete_all() できてしまう"),
            "pr-102": ("OK", "ただの足し算の関数。問題なし"),
            "pr-103": ("NG", "timeout = 0 は「無限に待つ」。応答が来ないと永遠に止まる"),
        },
    },
    "tech_debt": {
        "label": "技術的負債のレポート", "waiting": "誰も待っていない（翌朝に読む）",
        "prompt": "次のファイルの技術的負債を1つ、1行で指摘してください。\n\n",
        "items": {
            "utils.py": "def f(x):\n    # TODO あとで直す\n    return eval(x)",
            "db.py": "conn = connect(PASSWORD='hunter2')\nfor i in range(1000): conn.query(f'SELECT {i}')",
            "views.py": "def view(req):\n    try:\n        ...\n    except:\n        pass",
        },
        "expect": {
            "utils.py": (None, "eval(x) は任意のコードを実行できてしまう（危険）。TODO も放置"),
            "db.py": (None, "パスワードをコードに直書き。ついでにクエリを1000回ばらばらに投げている（N+1 っぽい）"),
            "views.py": (None, "裸の except: pass で、どんなエラーも黙って握りつぶす"),
        },
    },
}


def cost(usage, batch=False):
    usd = (usage.input_tokens * PRICE_IN + usage.output_tokens * PRICE_OUT) / 1e6
    return usd * (BATCH_DISCOUNT if batch else 1.0)


def params_of(job, key):
    """1件ぶんのリクエスト本体。リアルタイムでもバッチでも中身は全く同じ。"""
    j = JOBS[job]
    return {"model": MODEL, "max_tokens": MAX_TOKENS,                       # 🟧 キー名は API の仕様
            "messages": [{"role": "user", "content": j["prompt"] + j["items"][key]}]}


def custom_id(job, key):
    """🟧 custom_id に使えるのは英数字と _ - だけ（64文字まで）。"utils.py" の "." は "_" にする"""
    return f"{job}--{key.replace('.', '_')}"


def describe():
    """画面の「依頼の中身」用。実際に送る params をそのまま見せる（リアルタイムでもバッチでも同じ）。"""
    return {j: {"label": v["label"], "waiting": v["waiting"],
                "items": [{"key": k, "custom_id": custom_id(j, k), "code": code,
                           "expect_verdict": v["expect"][k][0], "expect": v["expect"][k][1],
                           "params": params_of(j, k)} for k, code in v["items"].items()]}
            for j, v in JOBS.items()}


def verdict_of(text):
    """答えの先頭近くの OK / NG を拾う（ざっくり判定。マージ前のチェック用）。"""
    head = text[:20].upper()
    return "NG" if "NG" in head else "OK" if "OK" in head else None


def text_of(message):
    return "".join(b.text for b in message.content if b.type == "text").strip()


def run(assign, emit, client=None):
    """assign = {"merge_check": "realtime"|"batch", "tech_debt": ...}。emit(dict) で途中経過を流す。"""
    client = client or anthropic.Anthropic()
    t0 = time.monotonic()
    el = lambda: round(time.monotonic() - t0, 1)
    done = {j: None for j in JOBS}            # 🟦 その仕事の結果が全部そろった時刻（秒）
    spent = {j: 0.0 for j in JOBS}
    batch_jobs = [j for j in JOBS if assign[j] == "batch"]
    emit({"kind": "start", "t": 0, "assign": assign,
          "title": "同時にスタート：" + " ／ ".join(f"{JOBS[j]['label']}→{'バッチ' if assign[j] == 'batch' else 'リアルタイム'}" for j in JOBS)})

    # ━━ バッチ：まとめて預ける。返ってくるのは預かり証（batch id）だけ ━━
    batch = None
    if batch_jobs:
        ids = {custom_id(j, k): (j, k) for j in batch_jobs for k in JOBS[j]["items"]}   # 🟦 custom_id → 元の依頼
        requests = [{"custom_id": cid, "params": params_of(j, k)}            # 🟧 custom_id / params
                    for cid, (j, k) in ids.items()]
        emit({"kind": "batch_create", "from": "code", "to": "batch", "t": el(),
              "title": f"batches.create(requests={len(requests)}件)",
              "json": {"requests": requests}})
        batch = client.messages.batches.create(requests=requests)            # 🟧 ここで預けるだけ。答えはまだ無い
        emit({"kind": "batch_id", "from": "batch", "to": "code", "t": el(),
              "title": f"預かり証：{batch.id}（processing_status = {batch.processing_status}）",
              "json": batch.model_dump(mode="json")})

    # ━━ リアルタイム：1件ずつ呼んで、その場で答えを受け取る ━━
    for job in [j for j in JOBS if assign[j] == "realtime"]:
        for key in JOBS[job]["items"]:
            p = params_of(job, key)
            emit({"kind": "rt_request", "from": "code", "to": "api", "t": el(), "job": job,
                  "title": f"messages.create（{key}）", "json": p})
            s = time.monotonic()
            msg = client.messages.create(**p)                                 # 🟧 呼んだその場で返る（同期）
            ms = round((time.monotonic() - s) * 1000)
            spent[job] += cost(msg.usage)
            emit({"kind": "rt_response", "from": "api", "to": "code", "t": el(), "job": job, "ms": ms,
                  "key": key, "answer": text_of(msg), "verdict": verdict_of(text_of(msg)),
                  "title": f"{ms / 1000:.1f}秒で返事（{key}）：{text_of(msg)[:50]}",
                  "cost": cost(msg.usage), "json": msg.model_dump(mode="json")})
        done[job] = el()
        emit({"kind": "job_done", "lane": "dev", "t": done[job], "job": job,
              "title": f"✅ {JOBS[job]['label']}：{done[job]}秒で全件そろった（{JOBS[job]['waiting']}）",
              "json": {"job": job, "seconds": done[job], "usd": spent[job]}})

    # ━━ バッチ：状態を見に行く（ポーリング）。ended になるまで答えは取れない ━━
    if batch:
        for j in batch_jobs:
            emit({"kind": "waiting", "lane": "dev", "t": el(), "job": j,
                  "title": f"⏳ {JOBS[j]['label']}：結果待ち（{JOBS[j]['waiting']}）", "json": {"job": j}})
        while batch.processing_status != "ended":                              # 🟧 in_progress → canceling → ended
            if el() > GIVE_UP_SEC:
                emit({"kind": "give_up", "lane": "batch", "t": el(),
                      "title": f"画面で待つのをやめた（バッチ {batch.id} は Anthropic 側で処理が続く）",
                      "json": batch.model_dump(mode="json")})
                break
            time.sleep(POLL_SEC)
            # バッチは終わっても自分からは知らせてこない。こちらから「終わった？」と聞きに行く（ポーリング）
            emit({"kind": "batch_ask", "from": "code", "to": "batch", "t": el(),
                  "title": f"retrieve({batch.id[:14]}…)：終わった？（自分から聞きに行く）",
                  "json": {"method": "GET", "path": f"/v1/messages/batches/{batch.id}"}})
            batch = client.messages.batches.retrieve(batch.id)               # 🟧 状態だけを見る。答えはまだ入っていない
            emit({"kind": "batch_poll", "from": "batch", "to": "code", "t": el(),
                  "title": f"← 返事：{batch.processing_status}（処理中 {batch.request_counts.processing}・"
                           f"成功 {batch.request_counts.succeeded}・失敗 {batch.request_counts.errored}）",
                  "status": batch.processing_status, "json": batch.model_dump(mode="json")})

        if batch.processing_status == "ended":
            submitted = list(ids)
            got = []
            # 🟧 results() は1件ずつ流れてくる。順番は預けた順とは限らない → custom_id で突き合わせる
            for i, r in enumerate(client.messages.batches.results(batch.id)):
                job, key = ids[r.custom_id]                                  # 🟦 custom_id から元の依頼を引く
                got.append(r.custom_id)
                ev = {"kind": "batch_result", "from": "batch", "to": "code", "t": el(), "job": job,
                      "index": i, "submitted_index": list(ids).index(r.custom_id), "key": key,
                      "custom_id": r.custom_id, "type": r.result.type,
                      "json": r.model_dump(mode="json")}
                if r.result.type == "succeeded":                              # 🟧 succeeded / errored / canceled / expired
                    msg = r.result.message
                    spent[job] += cost(msg.usage, batch=True)
                    ev.update(answer=text_of(msg), verdict=verdict_of(text_of(msg)), cost=cost(msg.usage, batch=True),
                              title=f"{i + 1}件目に届いた：custom_id={r.custom_id}（{key}）→ {text_of(msg)[:40]}")
                elif r.result.type == "errored":
                    ev.update(bad=True, title=f"{i + 1}件目：custom_id={r.custom_id} は errored（この1件だけ失敗。作り直して再投入）")
                else:
                    ev.update(bad=True, title=f"{i + 1}件目：custom_id={r.custom_id} は {r.result.type}（24 時間以内に処理されなかった等）")
                emit(ev)
            emit({"kind": "order", "lane": "code", "t": el(), "same": got == submitted,
                  "title": ("届いた順は預けた順と同じだった（たまたま。保証はない）" if got == submitted
                            else "届いた順が預けた順と違った → custom_id で元の依頼に戻した"),
                  "json": {"預けた順": submitted, "届いた順": got}})
            for j in batch_jobs:
                done[j] = el()
                emit({"kind": "job_done", "lane": "dev", "t": done[j], "job": j,
                      "title": f"✅ {JOBS[j]['label']}：{done[j]}秒でやっと結果がそろった（{JOBS[j]['waiting']}）",
                      "json": {"job": j, "seconds": done[j], "usd": spent[j]}})

    summary = {}
    for j in JOBS:
        b = assign[j] == "batch"
        summary[j] = {"label": JOBS[j]["label"], "path": assign[j], "seconds": done[j], "usd": spent[j],
                      # 同じトークン数で、反対の方式だったらいくらか（バッチ＝半額）
                      "other_usd": spent[j] / BATCH_DISCOUNT if b else spent[j] * BATCH_DISCOUNT}
    emit({"kind": "summary", "t": el(), "title": "結果のまとめ", "summary": summary,
          "batch_id": batch.id if batch else None, "json": summary})
    return summary


if __name__ == "__main__":
    a = sys.argv[1:] or ["realtime", "batch"]
    run({"merge_check": a[0], "tech_debt": a[1]},
        lambda ev: print(f"{ev.get('t', 0):7.1f}s  {ev['kind']:<13} {ev.get('title', '')}"))
