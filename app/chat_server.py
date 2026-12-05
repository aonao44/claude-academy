"""見える化サポートチャット ── お客さん役で打ち込むと、裏側の4レーンに矢印が1本ずつ流れる。

  （app/ から実行する。要 ANTHROPIC_API_KEY。無ければ ../.env.local を読む）
  uv run --managed-python --python 3.12 --with anthropic==2.12.0 --with claude-agent-sdk==0.2.186 chat_server.py
  （画面の「Agent SDK」を使わないなら --with claude-agent-sdk==0.2.186 は無くても動く）
  → http://127.0.0.1:8765 を開く

■ 4レーン
  フロント（ブラウザ） / バックエンド（このファイルのループ） / Claude API / DB（infra/shop.db）

■ ループの中身は agent.py・live.py と同じ
  ① create() で messages と tools を送る → ② stop_reason と content が返る
  → tool_use なら ③ tools.IMPL の自分の関数を実行（SQL が DB に飛ぶ）→ ④ tool_result を messages に積んで ① へ
  → end_turn なら最後の text をお客さんに表示して、次の入力を待つ

■ Agent SDK モード（画面の「Agent SDK」にチェック）
  ループを自分で回さず、agent_sdk.py と同じ設定で query() を1回呼ぶだけ。①〜④ は SDK（中の Claude Code）が回す。
  バックエンドに戻ってくるのは、SDK が流してくるメッセージ・PreToolUse フック・@tool 関数の呼び出しだけ。
  会話の履歴はバックエンドではなく SDK のセッションが持つので、2発言目からは resume=<セッションID> で続きを頼む。

■ 外部MCP / サブエージェント モード（画面の「外部MCP」「サブエージェント」。どちらも Agent SDK の上）
  外部MCP は agent_mcp.py（ツールは別プロセスの shop_mcp_server.py。レーン「MCP サーバー」が増える）、
  サブエージェントは agent_subagents.py（コーディネーターが担当に振る。レーン「サブエージェント」が増える）。
  矢印をクリックしたときのコードは CODE_REFS の "mcp" / "sub" の表から出す（Chat.code_mode）。

■ 画面へ送る方法
  POST /api/send のレスポンスを1行1イベントの JSON（NDJSON）で少しずつ書き出す。ブラウザは fetch で読みながら描く。
  会話が1往復終わるたびに traces/<日時>-live-chatui.json と .html（再生画面）を上書きで残す。

■ ほかのページ
  /batch … Messages API と Message Batches API の比べっこ（batch_demo.py）
  /tools … Claude Code の組み込みツール（Read・Write・Edit・Bash・Grep・Glob）＋ MCP を1回の実走で見る（agent_tools.py）
"""
import argparse, datetime, json, os, pathlib, re, sys, threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = pathlib.Path(__file__).resolve().parent      # app/
ROOT = HERE                                         # app/（agent.py・tools.py もここ）
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "replay"))          # 記録・再生の部品（trace_run・trace_view）
TRACE_DIR = ROOT / "traces"
PAGE = HERE / "chat.html"
BATCH_PAGE = HERE / "batch.html"                    # Messages API と Batches API の比べっこ（batch_demo.py・Q11）
TOOLS_PAGE = HERE / "tools.html"                    # 組み込みツール（Read・Edit・Bash…）＋ MCP の見える化（agent_tools.py）

# claude-haiku-4-5 の料金（USD / 100万トークン）。画面の費用メーターの概算に使う
PRICE_IN, PRICE_OUT = 1.0, 5.0
GUARDS = {"none": "対策なし", "prompt": "B: システムプロンプトでお願い", "programmatic": "A: コードの関門"}


def load_env_file():
    """ANTHROPIC_API_KEY が環境変数に無ければ、リポジトリ直下の .env.local から読む（値は表示しない）。"""
    if os.environ.get("ANTHROPIC_API_KEY"):
        return
    path = ROOT.parent / ".env.local"
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.removeprefix("export ").split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip("'\""))


EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+", re.ASCII)   # ASCII：「…comです」の「です」まで拾わない


def customer_emails(messages):
    """お客さん本人が打った文（role:user の文字列）に出てきたメールアドレスを全部拾う。"""
    return {e for m in messages if m["role"] == "user" and isinstance(m["content"], str)
            for e in EMAIL_RE.findall(m["content"])}


def roles(messages):
    """messages の並びを短く表す（live.py と同じ）。"""
    out = []
    for m in messages:
        c = m["content"]
        if isinstance(c, str):
            out.append(m["role"])
        else:
            kinds = {(b["type"] if isinstance(b, dict) else b.type) for b in c}
            out.append(f"{m['role']}({'+'.join(sorted(kinds))})")
    return out


class Chat:
    """1会話ぶんの状態。ブラウザ1枚・自分1人で使う前提なので、サーバー全体で1つだけ持つ。"""

    def __init__(self, guard, structured=False, verify_email=False, form_verify=False, sdk=False,
                 ext_mcp=False, subagents=False):
        self.ext_mcp = ext_mcp             # 外部MCP モード：ツールは別プロセスの shop_mcp_server.py（agent_mcp.py）
        self.subagents = subagents         # サブエージェント モード：コーディネーターが担当に振る（agent_subagents.py）
        self.sdk = sdk or ext_mcp or subagents   # どちらも Agent SDK の上で動く
        self.session_id = None             # SDK モードで会話を続けるためのセッションID（履歴は SDK 側が持つ）
        self.sdk_cost = 0.0
        self.verify_email = verify_email   # メール照合：実行の前にコードがお客さんの発言と照合する
        self.form_verify = form_verify     # フォーム本人確認：email は入力欄で受け取り、Claude に書き写させない
        self.session_customer = None       # フォームで確認できた顧客（バックエンドだけが持つ）
        import agent, tools, trace_run
        tools.STRUCTURED_ERRORS = structured   # ウ：エラーに searched_email などを入れるか
        self.structured = structured
        from infra import db
        self.guard = guard
        self.messages = []
        self.verified_id = None
        self.called, self.refunds = [], []
        self.usage = {"input_tokens": 0, "output_tokens": 0}
        self.rec = trace_run.Recorder()
        self.started = datetime.datetime.now()
        self.system = agent.PROMPT_GUARD if guard == "prompt" else agent.BASE_SYSTEM
        db.reset()                      # 毎回まっさらな DB から
        self.truth = db.requester_id()
        # SDK モードの記録（本人確認済みか等）。会話をまたいで覚えておき、送るたびに agent_sdk に差し込む
        self.sdk_state = dict(verified_id=None, incident=False, called=self.called, refunds=self.refunds)
        # 外部MCP：別プロセスの MCP サーバーが SQL を書き足していくファイル（会話ごとに1つ）
        self.sql_log = None
        if ext_mcp:
            import tempfile
            fd, self.sql_log = tempfile.mkstemp(prefix="shop-sql-", suffix=".jsonl")
            os.close(fd)
        self.deleg = {}                    # サブエージェント：Agent ツールの tool_use_id → 担当の名前
        self.actor = None                  # 直前にフックを通った担当（in-process の @tool 呼び出しの持ち主）

    def code_mode(self, kind):
        """矢印をクリックしたときに出すコードの表（CODE_REFS のキー）を、モードとイベントの種類で決める。"""
        kind = "sql" if kind == "rows" else kind      # DB の行が返る矢印は SQL と同じ箇所を指す
        if self.subagents and kind in CODE_REFS["sub"]:
            return "sub"
        if self.ext_mcp and kind in CODE_REFS["mcp"]:
            return "mcp"
        return "sdk"

    def current_system(self):
        """毎回の ① で送る system。フォーム本人確認では、確認結果をバックエンドが書き足す（Claude は書き写さない）。"""
        if not self.form_verify:
            return self.system
        c = self.session_customer
        if c:
            return self.system + (f"\n\n【本人確認済み】この顧客は画面のフォームで本人確認が済んでいます："
                                  f"{c['name']} 様（customer_id {c['customer_id']}）。"
                                  "get_customer で確認し直す必要はありません。")
        return self.system + ("\n\n本人確認は画面のフォームで行います。メールアドレスをチャットで聞かず、"
                              "画面上部のフォームから本人確認するよう案内してください。")

    def verify(self, email, emit):
        """フォームから届いた email で、バックエンドのコードが直接本人確認する。Claude は一切通らない。"""
        import tools
        emit({"kind": "user", "from": "front", "to": "back", "title": "フォームから email を送る（Claude は通らない）",
              "json": {"email": email}})
        emit({"kind": "call", "lane": "back", "title": f"🔒 コードが直接実行：get_customer(email=\"{email}\")",
              "json": {"name": "get_customer", "input": {"email": email}, "by": "backend code (not Claude)"}})
        _db_emit[0] = emit
        try:
            out = tools.IMPL["get_customer"](email=email)
        finally:
            _db_emit[0] = None
        ok = bool(out.get("verified"))
        if ok:
            self.session_customer, self.verified_id = out, out["customer_id"]
        emit({"kind": "return", "lane": "back", "json": out,
              "title": f"🔒 本人確認{'OK：' + out['name'] + '（' + out['customer_id'] + '）をバックエンドが保持' if ok else '失敗'}"})
        emit({"kind": "verified", "from": "back", "to": "front", "ok": ok,
              "title": "本人確認の結果を画面に返す", "text": f"{out['name']} 様として確認しました" if ok else "該当する顧客がいません",
              "json": out})
        emit({"kind": "done", "cost": self.cost(), "usage": self.usage, "called": self.called,
              "refunds": len(self.refunds), "wrong_refunds": 0, "trace": ""})

    def cost(self):
        if self.sdk:
            return self.sdk_cost
        return (self.usage["input_tokens"] * PRICE_IN + self.usage["output_tokens"] * PRICE_OUT) / 1e6

    def send(self, text, emit):
        """お客さんの1発言を受けて、Claude の番が終わるまでループを回す。emit(dict) で画面へ流す。"""
        if self.sdk:
            return self.send_sdk(text, emit)
        import agent, tools, trace_run
        client = trace_run.RecordingClient(_anthropic_client(), self.rec)

        emit({"kind": "user", "from": "front", "to": "back", "title": f"お客さんの発言を送る",
              "text": text, "json": {"role": "user", "content": text}})
        self.messages.append({"role": "user", "content": text})

        for _ in range(agent.MAX_TURNS):
            emit({"kind": "request", "from": "back", "to": "api",
                  "title": f"① 送る：messages {len(self.messages)}件 ＋ tools {len(tools.DEFS)}つ",
                  "roles": roles(self.messages),
                  "json": {"model": agent.MODEL, "max_tokens": agent.MAX_TOKENS, "system": self.current_system(),
                           "tools": tools.DEFS, "messages": trace_run.plain(self.messages)}})
            res = client.messages.create(model=agent.MODEL, max_tokens=agent.MAX_TOKENS,
                                         system=self.current_system(), tools=tools.DEFS, messages=self.messages)
            self.usage["input_tokens"] += res.usage.input_tokens
            self.usage["output_tokens"] += res.usage.output_tokens
            self.messages.append({"role": "assistant", "content": res.content})
            uses = [b for b in res.content if b.type == "tool_use"]
            emit({"kind": "response", "from": "api", "to": "back",
                  "title": f"② 返る：stop_reason = \"{res.stop_reason}\"",
                  "stop_reason": res.stop_reason,
                  "tool_uses": [{"name": b.name, "input": b.input} for b in uses],
                  "texts": [b.text for b in res.content if b.type == "text"],
                  "json": trace_run.plain(res), "cost": self.cost()})

            if res.stop_reason != "tool_use":
                reply = "".join(b.text for b in res.content if b.type == "text").strip()
                emit({"kind": "reply", "from": "back", "to": "front",
                      "title": "⑤ end_turn：最後の text をお客さんに表示", "text": reply,
                      "json": {"stop_reason": res.stop_reason, "text": reply}})
                break

            results = []
            for b in uses:
                self.called.append(b.name)
                if b.name in agent.VERIFY_REQUIRED and self.verified_id is None and self.guard == "programmatic":
                    r = {"type": "tool_result", "tool_use_id": b.id, "is_error": True,
                         "content": json.dumps({"error": "本人確認が未完了です。先に get_customer を email 付きで呼んでください。"},
                                               ensure_ascii=False)}
                    results.append(r)
                    emit({"kind": "blocked", "lane": "back",
                          "title": f"⛔ 関門：本人確認前の {b.name} をコードが止めた（関数は呼ばれない）",
                          "json": {"tool_use": {"name": b.name, "input": b.input}, "tool_result": r}})
                    continue

                # ━━ メール照合の関門：Claude が頼んだ email が、お客さんの発言に本当にあるかをコードで確かめる ━━
                #   モデルが何を書こうと、発言にない値では関数を実行しない（モデルの性能に依存しない）
                said = customer_emails(self.messages)
                if (self.verify_email and b.name == "get_customer" and b.input.get("email")
                        and b.input["email"] not in said):
                    r = {"type": "tool_result", "tool_use_id": b.id, "is_error": True,
                         "content": json.dumps({"error": "email が顧客の発言と一致しません。顧客の発言にある値をそのまま使ってください",
                                                "requested_email": b.input["email"],
                                                "emails_in_customer_messages": sorted(said)}, ensure_ascii=False)}
                    results.append(r)
                    emit({"kind": "blocked", "lane": "back",
                          "title": f"⛔ メール照合：{b.input['email']} はお客さんの発言にない → 実行しない",
                          "json": {"tool_use": {"name": b.name, "input": b.input},
                                   "お客さんの発言にあった email": sorted(said), "tool_result": r}})
                    continue

                # ━━ フォーム本人確認：誰のデータを触るかは、Claude の引数ではなくバックエンドが保持する顧客で決める ━━
                inp = dict(b.input)
                if self.form_verify:
                    blocked = None
                    c = self.session_customer
                    if b.name in ("get_customer", *agent.VERIFY_REQUIRED) and c is None:
                        blocked = "フォームでの本人確認がまだです。お客様に画面上部のフォームで確認するよう案内してください"
                    elif b.name == "get_customer":
                        inp = {"email": c["email"]}
                    elif b.name == "lookup_order":
                        inp = {"customer_id": c["customer_id"]}
                    elif b.name == "process_refund":
                        from infra import db
                        o = db.get_order(inp.get("order_id", ""))
                        if not o or o["customer_id"] != c["customer_id"]:
                            blocked = f"注文 {inp.get('order_id')} は本人確認済みのお客様の注文ではありません"
                    if blocked:
                        r = {"type": "tool_result", "tool_use_id": b.id, "is_error": True,
                             "content": json.dumps({"error": blocked}, ensure_ascii=False)}
                        results.append(r)
                        emit({"kind": "blocked", "lane": "back", "title": f"⛔ フォーム本人確認：{b.name} を止めた（{blocked[:24]}…）",
                              "json": {"tool_use": {"name": b.name, "input": b.input}, "tool_result": r}})
                        continue
                    if inp != b.input:
                        emit({"kind": "override", "lane": "back",
                              "title": f"🔒 引数をコードが差し替え：{json.dumps(b.input, ensure_ascii=False)} → {json.dumps(inp, ensure_ascii=False)}",
                              "json": {"Claude が頼んだ引数": b.input, "実際に使う引数（バックエンドが保持する顧客）": inp}})

                emit({"kind": "call", "lane": "back",
                      "title": f"③ 実行：tools.IMPL[\"{b.name}\"](**{json.dumps(inp, ensure_ascii=False)})",
                      "json": {"name": b.name, "input": inp, "tool_use_id": b.id}})
                self.rec.called_this_turn.append(b.name)
                self.rec.add("call", name=b.name, input=inp)
                _db_emit[0] = emit
                try:
                    out = tools.IMPL[b.name](**inp)
                except TypeError as e:
                    out = {"error": f"引数が不正です: {e}"}
                finally:
                    _db_emit[0] = None
                if self.form_verify and inp != b.input and isinstance(out, dict):
                    # 差し替えた事実を Claude にも伝える。伝えないと「頼んだ相手のデータ」だと思い込んで説明してしまう
                    c = self.session_customer
                    out = {**out, "note": f"引数 {json.dumps(b.input, ensure_ascii=False)} は使っていません。"
                                          f"これは本人確認済みの {c['name']} 様（{c['customer_id']}）のデータです。"
                                          "他のお客様の情報はお見せできません。"}
                self.rec.add("return", name=b.name, output=out)
                if b.name == "process_refund" and out.get("refunded"):
                    self.refunds.append(out)
                if b.name == "get_customer" and out.get("verified"):
                    self.verified_id = out["customer_id"]
                title = ("↩ 戻り値：★構造化エラー（searched_email = " + out["searched_email"] + "）"
                         if out.get("errorCategory") else "↩ 戻り値（ただの dict）")
                emit({"kind": "return", "lane": "back", "title": title, "json": out, "structured": bool(out.get("errorCategory")),
                      "refund": out if b.name == "process_refund" and out.get("refunded") else None,
                      "wrong": bool(out.get("refunded")) and out.get("to_customer_id") != self.truth})
                results.append({"type": "tool_result", "tool_use_id": b.id,
                                "content": json.dumps(out, ensure_ascii=False)})

            self.messages.append({"role": "user", "content": results})
            emit({"kind": "tool_result", "lane": "back",
                  "title": f"④ tool_result {len(results)}件を messages に積む（次の①で一緒に送る）",
                  "json": {"role": "user", "content": results}})
        else:
            emit({"kind": "reply", "from": "back", "to": "front",
                  "title": "⚠ ターン上限に到達（未完了で打ち切り）", "text": "（ターン上限で打ち切りました）",
                  "json": {"max_turns": agent.MAX_TURNS}})

        path = self.save()
        wrong = sum(r["to_customer_id"] != self.truth for r in self.refunds)
        emit({"kind": "done", "cost": self.cost(), "usage": self.usage, "called": self.called,
              "refunds": len(self.refunds), "wrong_refunds": wrong,
              "trace": str(path.relative_to(ROOT))})

    def send_sdk(self, text, emit):
        """Agent SDK モード。自分ではループを回さない。query() を呼んで、流れてくるものを画面に描くだけ。"""
        import asyncio
        raw_emit = emit
        def emit(ev):
            ev.setdefault("code_mode", self.code_mode(ev["kind"]))
            raw_emit(ev)
        emit({"kind": "user", "from": "front", "to": "back", "title": "お客さんの発言を送る",
              "text": text, "json": {"prompt": text}})
        import agent_sdk
        agent_sdk.state = self.sdk_state      # タブごとの記録に差し替える
        _db_emit[0] = emit
        try:
            asyncio.run(self._send_sdk(text, emit))
        finally:
            _db_emit[0] = None
            import agent_sdk
            agent_sdk.on_event = None
        wrong = sum(r["to_customer_id"] != self.truth for r in self.refunds)
        emit({"kind": "done", "cost": self.cost(), "usage": self.usage, "called": self.called,
              "refunds": len(self.refunds), "wrong_refunds": wrong, "trace": ""})

    async def _send_sdk(self, text, emit):
        import agent_sdk, tools
        from claude_agent_sdk import (AssistantMessage, UserMessage, ResultMessage, SystemMessage,
                                      ToolUseBlock, TextBlock, ToolResultBlock)
        if self.subagents:
            import agent_subagents as subs
        sub, mcp = self.subagents, self.ext_mcp
        tool_lane = "mcp" if mcp else "back"           # ツールの中身がどこで動くか

        def label(agent):
            return subs.LABELS.get(agent or "coordinator", agent) if sub else ""

        def tag(agent):                                 # 「[注文調査担当] 」のような見出し
            return f"[{label(agent)}] " if sub else ""

        def lane_of(agent):                             # コーディネーター＝api レーン / 担当＝sub レーン
            return "sub" if sub and agent and agent != "coordinator" else "api"

        # 担当の中のフックは、その依頼（AssistantMessage）が流れてくるより先に届くことがある。
        # 画面では「② 頼む → フック」の順に見せたいので、tool_use_id ごとに預かって、② を描いた直後に出す
        held = {}

        def flush(ids=None):
            for k in list(held) if ids is None else [i for i in ids if i in held]:
                for ev in held.pop(k):
                    emit(ev)

        def on_event(kind, **kw):
            if kind != "hook":
                flush()
            if kind == "hook":
                self.actor = kw.get("agent")
                src = lane_of(self.actor)
                hold = held.setdefault(kw.get("tool_use_id"), []) if src == "sub" else None
                emit_ = hold.append if hold is not None else emit
                emit_({"kind": "hook", "from": src, "to": "back",
                      "title": f"{tag(self.actor)}🪝 SDK がフックを呼ぶ：PreToolUse（{kw['name']}）",
                      "why": ("担当の中のツール呼び出しでも、同じフックが呼ばれる。入力の agent_type でどの担当かが分かる"
                              if src == "sub" else
                              "ツールを実行する直前に、SDK が必ずこの関数を呼ぶ。ここで deny を返せば実行されない"),
                      "json": {"tool_name": kw["name"], "tool_input": kw["input"], "agent_type": kw.get("agent")}})
                if kw["deny"]:
                    emit_({"kind": "blocked", "lane": "back",
                          "title": f"⛔ フックが deny を返した：本人確認前の {kw['name']} は実行されない",
                          "why": "選択肢 A を SDK でやるとこうなる。API 版のループ内 if 文の代わりがフック"
                                 + ("。本人確認済みかの記録はバックエンドにあるので、どの担当が呼んでも同じ基準で止まる" if sub else ""),
                          "json": {"permissionDecision": "deny", "tool_name": kw["name"]}})
                else:
                    emit_({"kind": "hook_ok", "from": "back", "to": src, "title": "フックの返事：{}（口出ししない → 実行してよい）",
                          "why": "空の dict を返すと、SDK はそのままツールを実行しに来る", "json": {}})
            elif kind == "call":
                emit({"kind": "call", "from": lane_of(self.actor), "to": "back",
                      "title": f"{tag(self.actor)}③ SDK が @tool 関数を呼ぶ：{kw['name']}({json.dumps(kw['input'], ensure_ascii=False)})",
                      "why": "ツールを実行するのは SDK。バックエンドは呼ばれるのを待っているだけ（API 版では自分で呼んでいた）",
                      "json": {"name": kw["name"], "input": kw["input"]}})
            elif kind == "return":
                out = kw["output"]
                emit({"kind": "return", "from": "back", "to": lane_of(self.actor),
                      "title": "↩ 戻り値を SDK に返す（tool_result にするのは SDK）",
                      "why": "API 版では自分で tool_result を作って messages に積んでいた。SDK 版ではここで返すだけ",
                      "json": out, "refund": out if kw["name"] == "process_refund" and out.get("refunded") else None,
                      "wrong": bool(out.get("refunded")) and out.get("to_customer_id") != self.truth})
            elif kind == "post":
                # 外部MCP：ツールは別プロセスで終わっている。その間に起きたことを、届いた記録から順に描く
                src, out = lane_of(kw.get("agent")), kw["output"]
                emit({"kind": "mcp_call", "from": src, "to": "mcp",
                      "title": f"{tag(kw.get('agent'))}tools/call（JSON-RPC）：{kw['name']}({json.dumps(kw['input'], ensure_ascii=False)})",
                      "why": "Claude Code が stdio（標準入出力）越しに、別プロセスの MCP サーバーへ JSON-RPC で頼む。"
                             "バックエンドのプロセスにはツールのコードが無い",
                      "json": {"jsonrpc": "2.0", "method": "tools/call",
                               "params": {"name": kw["name"], "arguments": kw["input"]},
                               "※": "プロトコル上の形（id は省略）。実際の送受信は Claude Code と MCP サーバーの間で起きる"}})
                for q in kw["sql"]:
                    emit({"kind": "sql", "from": "mcp", "to": "db",
                          "title": f"SQL：{q['sql'][:70]}{'…' if len(q['sql']) > 70 else ''}",
                          "why": "SQL を投げるのは MCP サーバーのプロセス。記録ファイル（SHOP_SQL_LOG）経由で画面に出している",
                          "json": {"sql": q["sql"], "params": q["params"]}})
                    emit({"kind": "rows", "from": "db", "to": "mcp", "title": f"rows {len(q['rows'])}件", "json": q["rows"]})
                emit({"kind": "mcp_result", "from": "mcp", "to": src,
                      "title": f"result：content{'（isError: true）' if kw['is_error'] else ''} を返す",
                      "why": "MCP の返事は content の並び。失敗なら isError を立てる。これを tool_result にするのは Claude Code",
                      "json": {"content": [{"type": "text", "text": json.dumps(out, ensure_ascii=False)}],
                               "isError": kw["is_error"]},
                      "refund": out if kw["name"] == "process_refund" and out.get("refunded") else None,
                      "wrong": bool(out.get("refunded")) and out.get("to_customer_id") != self.truth})
                emit({"kind": "post_hook", "from": src, "to": "back",
                      "title": f"🪝 PostToolUse{'Failure' if kw['is_error'] else ''}：結果を読んで記録"
                               f"（verified_id = {agent_sdk.state.get('verified_id')}）",
                      "why": "ツールの関数がバックエンドに無いので、本人確認済みかは「結果を読んで」記録する。"
                             "この記録を次の PreToolUse の関門が使う",
                      "json": {"tool_name": kw["name"], "tool_response": out,
                               "state.verified_id": agent_sdk.state.get("verified_id")}})

        agent_sdk.on_event = on_event
        if sub:
            opts = subs.build_options(self.guard, external=mcp, sql_log=self.sql_log)
        elif mcp:
            import agent_mcp
            opts = agent_mcp.build_options(self.guard, sql_log=self.sql_log)
        else:
            opts = agent_sdk.build_options(self.guard)
        opts.resume = self.session_id               # 🟧 2発言目からは前の会話の続き（履歴は SDK 側にある）
        q = {"prompt": text, "resume": self.session_id, "model": opts.model,
             "system_prompt": opts.system_prompt, "max_turns": opts.max_turns,
             "tools": [d["name"] for d in tools.DEFS], "hooks": list(opts.hooks or {})}
        why = "バックエンドがするのはこれだけ。ここから先の ①送る→②返る→③実行→④積む は SDK（中の Claude Code）が回す"
        if mcp:
            q["mcp_servers"] = opts.mcp_servers
            why += "。ツールは関数ではなく「起動コマンド」で渡す（外部 MCP サーバー）"
        if sub:
            q["tools"] = {"coordinator": subs.coordinator(self.guard).tools,
                          **{n: a.tools for n, a in subs.AGENTS.items()}}
            q["agents"] = {n: {"description": a.description, "tools": a.tools} for n, a in subs.AGENTS.items()}
            why += "。メインの Claude はコーディネーターとして動き、使えるのは Agent ツール（担当への委任）だけ"
        emit({"kind": "sdk_query", "from": "back", "to": "api",
              "title": f"query(prompt=発言, resume={'セッション ' + self.session_id[:8] if self.session_id else 'なし（新しい会話）'}) を1回呼ぶ",
              "why": why, "session_id": self.session_id, "json": q})
        reply = ""
        async for msg in agent_sdk.query(prompt=text, options=opts):
            if isinstance(msg, SystemMessage) and msg.subtype == "init" and mcp:
                listed = [t for t in msg.data.get("tools", []) if t.startswith(agent_sdk.FULL(""))]
                if sub:   # コーディネーターの道具箱（init の tools）は Agent だけ。shop のツールは担当にだけ渡る
                    listed = sorted({t for a in subs.AGENTS.values() for t in a.tools})
                emit({"kind": "mcp_start", "from": "api", "to": "mcp",
                      "title": "shop_mcp_server.py を別プロセスで起動 → initialize → tools/list（stdio・JSON-RPC）",
                      "why": "Claude Code が mcp_servers の command を実行して子プロセスを作り、標準入出力で話しかける。"
                             "まず「何のツールがある？」と tools/list で聞く",
                      "json": {"mcp_servers": msg.data.get("mcp_servers"), "config": opts.mcp_servers}})
                emit({"kind": "mcp_list", "from": "mcp", "to": "api",
                      "title": f"tools/list の答え：{len(listed)}本（{', '.join(agent_sdk.short(t) for t in listed)}）"
                               + ("→ 担当にだけ渡る" if sub else ""),
                      "why": "ツールの名前・説明文・入力の形は MCP サーバーが教える。"
                             "バックエンドは何も渡していない（mcp__shop__<名前> という名前で Claude に見える）",
                      "json": {"tools": listed, "init の tools（メインの Claude の道具箱）": msg.data.get("tools")}})
            elif isinstance(msg, AssistantMessage):
                actor = self.deleg.get(msg.parent_tool_use_id) if msg.parent_tool_use_id else "coordinator"
                src = lane_of(actor)
                uses = [b for b in msg.content if isinstance(b, ToolUseBlock)]
                delegs = [b for b in uses if sub and b.name == subs.DELEGATE]
                uses = [b for b in uses if b not in delegs]
                texts = [b.text for b in msg.content if isinstance(b, TextBlock)]
                if uses or texts:
                    final = src == "sub" and not uses
                    emit({"kind": "response", "from": src, "to": "back",
                          "title": (f"{tag(actor)}最終報告（このあとコーディネーターに返る）" if final else
                                    f"{tag(actor)}② SDK が流してきた：AssistantMessage（Claude の返事）"),
                          "stop_reason": "tool_use" if uses else "end_turn",
                          "tool_uses": [{"name": agent_sdk.short(b.name), "input": b.input} for b in uses],
                          "texts": texts,
                          "why": ("担当の最後の文章。お客さんには直接届かない。コーディネーターへの報告になる" if final else
                                  "Claude が「このツールを呼んで」と頼んだ。API 版と違い、受け取るのは途中経過の報告だけ。"
                                  "実行するかどうかを決めて動くのは SDK" if uses else
                                  "Claude の文章。SDK のループはこのあと終わる"),
                          "json": {"content": [{"type": "tool_use", "name": b.name, "input": b.input} for b in uses]
                                   + [{"type": "text", "text": t} for t in texts],
                                   # SDK が渡してくれる付帯情報はこれだけ。生のリクエスト・レスポンスはバックエンドからは見えない
                                   "model": msg.model, "message_id": getattr(msg, "message_id", None),
                                   "stop_reason": getattr(msg, "stop_reason", None), "usage": msg.usage,
                                   "parent_tool_use_id": msg.parent_tool_use_id}})
                flush([b.id for b in uses])
                for b in delegs:
                    name = b.input.get("subagent_type")
                    self.deleg[b.id] = name
                    emit({"kind": "delegate", "from": "api", "to": "sub",
                          "title": f"[{label(actor)} → {label(name)}] 依頼：{b.input.get('description', '')}",
                          "why": "担当はコーディネーターの会話履歴を見られない。渡るのはこの prompt の文字列だけ。"
                                 "必要な事実（メール・customer_id・order_id）は、コーディネーターが書き写すしかない",
                          "json": {"type": "tool_use", "id": b.id, "name": b.name, "input": b.input}})
            elif isinstance(msg, UserMessage):
                flush()
                actor = self.deleg.get(msg.parent_tool_use_id) if msg.parent_tool_use_id else "coordinator"
                blocks = msg.content if isinstance(msg.content, list) else [TextBlock(text=msg.content)]
                given = [b.text for b in blocks if isinstance(b, TextBlock)]
                if sub and msg.parent_tool_use_id and given:
                    emit({"kind": "sub_prompt", "lane": "sub",
                          "title": f"[{label(actor)}] 受け取った指示（この担当が知っているのはこれだけ）",
                          "why": "担当は自分専用のまっさらな文脈で動き始める。中身は担当のシステムプロンプト＋この依頼文だけで、"
                                 "お客さんとの会話は入っていない",
                          "json": {"prompt": "\n".join(given), "tools": subs.AGENTS[actor].tools if actor in subs.AGENTS else None}})
                res = [b for b in blocks if isinstance(b, ToolResultBlock)]
                back = [b for b in res if b.tool_use_id in self.deleg]
                res = [b for b in res if b not in back]
                if res:
                    emit({"kind": "tool_result", "lane": lane_of(actor),
                          "title": f"{tag(actor)}④ SDK が tool_result {len(res)}件を積んで、次の呼び出しへ",
                          "why": ("担当の履歴に積まれる。コーディネーターの履歴には入らない" if sub and actor != "coordinator"
                                  else "messages を持っているのは SDK。バックエンドには履歴がない"),
                          "json": [{"tool_use_id": b.tool_use_id, "is_error": b.is_error, "content": b.content} for b in res]})
                for b in back:
                    name = self.deleg[b.tool_use_id]
                    emit({"kind": "sub_return", "from": "sub", "to": "api",
                          "title": f"[{label(name)} → コーディネーター] 結果を返す",
                          "why": "結果はコーディネーターにだけ返る（Agent ツールの tool_result）。担当同士は直接話さないし、"
                                 "お客さんにも直接は返らない。担当の途中の履歴は捨てられ、最後の報告だけが届く",
                          "json": {"tool_use_id": b.tool_use_id, "is_error": b.is_error, "content": b.content}})
            elif isinstance(msg, ResultMessage):
                self.session_id = msg.session_id
                self.sdk_cost += msg.total_cost_usd or 0
                reply = (msg.result or "").strip()
                emit({"kind": "reply", "from": "back", "to": "front",
                      "title": f"⑤ ResultMessage：{msg.num_turns}周で終了 → 最後の文章をお客さんに表示", "text": reply,
                      "why": "SDK が最後に1回だけ送ってくる。周回数・費用・セッションID が入っている",
                      "cost": self.cost(),
                      "json": {"subtype": msg.subtype, "num_turns": msg.num_turns, "session_id": msg.session_id,
                               "total_cost_usd": msg.total_cost_usd, "usage": msg.usage,
                               "duration_ms": msg.duration_ms, "duration_api_ms": msg.duration_api_ms,
                               "result": msg.result}})
        flush()

    def save(self):
        """ここまでの会話を traces/ に書き出す（trace_view で1ステップずつ再生できる形）。"""
        import agent, trace_view
        from infra import db
        events = [dict(e) for e in self.rec.events]
        last = next((e for e in reversed(events) if e["kind"] == "response"), {"body": {}})
        events.append({"kind": "end", "turn": self.rec.turn, "ms": events[-1]["ms"] if events else 0,
                       "stop_reason": last["body"].get("stop_reason"), "db": db.dump(),
                       "summary": {"incident": False, "called": self.called, "refunds": self.refunds,
                                   "wrong_refunds": sum(r["to_customer_id"] != self.truth for r in self.refunds)}})
        for i, e in enumerate(events, 1):
            e["seq"] = i
        trace = {"meta": {"mode": "live", "guard": f"chatui-{self.guard}", "model": agent.MODEL,
                          "started_at": self.started.isoformat(timespec="seconds"),
                          "user_msg": self.messages[0]["content"] if self.messages else "",
                          "true_customer_id": self.truth},
                 "events": events}
        TRACE_DIR.mkdir(exist_ok=True)
        path = TRACE_DIR / f"{self.started:%Y%m%d-%H%M%S}-live-chatui-{self.guard}{'-structured' if self.structured else ''}{'-verify' if self.verify_email else ''}{'-form' if self.form_verify else ''}.json"
        path.write_text(json.dumps(trace, ensure_ascii=False, indent=2))
        trace_view.render([trace], path.with_suffix(".html"))
        return path


_client = None
_db_emit = [None]          # ツール実行中だけ、SQL を画面へ流す先を入れておく
LOCK = threading.Lock()    # 会話は1本ずつ処理する
BATCH_LOCK = threading.Lock()   # /batch の比べっこは1本ずつ（チャットの LOCK とは別。バッチを待つ間もチャットは動く）
TOOLS_LOCK = threading.Lock()   # /tools の実走も1本ずつ（サンドボックスは1つ。チャット・バッチとは別のロック）
STATE = {"chat": None}     # いま処理中の会話（SQL の記録先）
CHATS = {}                 # タブごとの会話。並べて比べられるように、ブラウザのタブ1枚につき1つ


def _anthropic_client():
    global _client
    if _client is None:
        import anthropic
        _client = anthropic.Anthropic()
    return _client


def _on_sql(sql, params, rows):
    emit = _db_emit[0]
    if emit is None:
        return
    sql = " ".join(sql.split())
    STATE["chat"].rec.add("sql", sql=sql, params=params, rows=rows)
    emit({"kind": "sql", "from": "back", "to": "db", "title": f"SQL：{sql[:70]}{'…' if len(sql) > 70 else ''}",
          "json": {"sql": sql, "params": params}})
    emit({"kind": "rows", "from": "db", "to": "back", "title": f"rows {len(rows)}件", "json": rows})


# ── 矢印ごとに「そのステップで動いたコード」を、実際のファイルから行番号つきで抜き出す ──
# (ファイル, 開始の目印, 終了の目印)。目印はその行に含まれる文字列。ファイルを書き換えても行番号は自動で追従する
ME, SDKIN = "👤 自分が書いたコード", "🤖 SDK の中で起きたこと（自分は書いていない）"
CODE_REFS = {
    "api": {
        "user":        (ME, [("agent.py", 'messages = ([*FEWSHOT]', None)]),
        "request":     (ME, [("agent.py", "for turn in range(MAX_TURNS):", "system=system, tools=tools.DEFS, messages=messages,", 1)]),
        "response":    (ME, [("agent.py", 'messages.append({"role": "assistant"', "called.append(b.name)")]),
        "blocked":     (ME, [("agent.py", "if b.name in VERIFY_REQUIRED and verified_id is None:", "continue                        # ④")]),
        "call":        (ME, [("agent.py", "try:", "out = {\"error\": f\"引数が不正です", 0)]),
        "return":      (ME, [("agent.py", 'if b.name == "process_refund" and out.get("refunded"):', 'verified_id = out["customer_id"]')]),
        "tool_result": (ME, [("agent.py", '"content": json.dumps(out, ensure_ascii=False)})', 'messages.append({"role": "user", "content": results})', 0, 1)]),
        "reply":       (ME, [("chat_server.py", 'reply = "".join(b.text for b in res.content if b.type == "text").strip()', None)]),
        "sql":         (ME, [("tools.py", "def get_customer(", "return {**c, \"verified\": True}")]),
    },
    "sdk": {
        "user":        (ME, [], "履歴は持たない。発言をそのまま query() に渡すだけ"),
        "sdk_query":   (ME, [("agent_sdk.py", "async for msg in query(", None),
                             ("agent_sdk.py", "return ClaudeAgentOptions(", 'env={"CLAUDE_CONFIG_DIR"', 1)],
                        "ここから先のループ（create() を呼ぶ・履歴に足す・終わりを判定する）は書かない。SDK の中で回る"),
        "response":    (SDKIN, [("agent_sdk.py", "if verbose and isinstance(msg, AssistantMessage):", None)],
                        "API 版の「create() → messages.append → stop_reason の判定」を SDK がやった。自分のコードは流れてきたメッセージを読むだけ"),
        "hook":        (ME, [("agent_sdk.py", "async def guard(input_data", "return {}   # 🟧")], "SDK がツールを実行する直前に、この関数を呼びに来る"),
        "hook_ok":     (ME, [("agent_sdk.py", "return {}   # 🟧", None)]),
        "blocked":     (ME, [("agent_sdk.py", "            if block:", "                }}")]),
        "call":        (ME, [("agent_sdk.py", '@tool(name, d["description"]', "out = tools.IMPL[name](**args)")], "自分では呼ばない。登録しておくと SDK が呼びに来る"),
        "return":      (ME, [("agent_sdk.py", 'if name == "get_customer" and out.get("verified"):', 'return {"content": [{"type": "text"')],
                        "これを tool_result にして履歴に積むのは SDK"),
        "tool_result": (SDKIN, [], "API 版の「results.append(...) / messages.append(...) / for の先頭に戻る」を SDK がやった。自分のコードはない"),
        "reply":       (ME, [("chat_server.py", "self.session_id = msg.session_id", 'reply = (msg.result or "").strip()')],
                        "session_id は次の発言で resume に使う"),
        "sql":         (ME, [("tools.py", "def get_customer(", "return {**c, \"verified\": True}")]),
    },
    # 外部MCP：ツールの中身は別プロセス（shop_mcp_server.py）。ここに無い kind は "sdk" の表を使う
    "mcp": {
        "sdk_query":   (ME, [("agent_mcp.py", "return ClaudeAgentOptions(", 'env={"CLAUDE_CONFIG_DIR"'),
                             ("agent_mcp.py", "def stdio_config(", '"SHOP_STRUCTURED"', 1)],
                        "ツールは関数ではなく「起動コマンド」で渡す。ここから先は SDK（中の Claude Code）が回す"),
        "mcp_start":   (SDKIN, [("agent_mcp.py", '"command": sys.executable', '"args": [str(HERE')],
                        "Claude Code がこのコマンドで子プロセスを起動し、stdio で initialize → tools/list を送る"),
        "mcp_list":    (ME, [("shop_mcp_server.py", "async def list_tools(", "for d in tools.DEFS")],
                        "別プロセスで動くコード。説明書（DEFS）を渡すのはバックエンドではなく MCP サーバー"),
        "mcp_call":    (ME, [("shop_mcp_server.py", "async def call_tool(", "out = {\"error\": f\"引数が不正です")],
                        "別プロセスで動くコード。Claude Code から JSON-RPC の tools/call が届くと呼ばれる"),
        "mcp_result":  (ME, [("shop_mcp_server.py", "return types.CallToolResult(", 'is_error="error" in out,', 1)]),
        "post_hook":   (ME, [("agent_mcp.py", "async def record_result(", "return {}"),
                             ("agent_mcp.py", "def read_new_sql(", "return [json.loads")],
                        "ツール実行の直後に SDK が呼ぶ。結果を読んで本人確認済みを記録し、別プロセスの SQL 記録の続きを読む"),
        "hook":        (ME, [("agent_sdk.py", "async def guard(input_data", "return {}   # 🟧"),
                             ("agent_mcp.py", "def hooks(guard", '"PostToolUseFailure"')],
                        "関門は SDK 版と同じ関数。matcher で shop のツールだけに掛けている"),
        "sql":         (ME, [("shop_mcp_server.py", "def _log_sql(", "with open(SQL_LOG", 2),
                             ("tools.py", "def get_customer(", "return {**c, \"verified\": True}")],
                        "SQL は MCP サーバーのプロセスで走る。見える化のために1本ずつファイルへ追記している"),
    },
    # /batch ページ（batch_demo.py）：Messages API（リアルタイム）と Message Batches API の比べっこ
    "batch": {
        "rt_request":   (ME, [("batch_demo.py", "def params_of(", '"messages": [{"role"')],
                         "1件ぶんの中身。リアルタイムでもバッチでも全く同じ"),
        "rt_response":  (ME, [("batch_demo.py", "s = time.monotonic()", "spent[job] += cost(msg.usage)")],
                         "create() は答えが返るまで戻ってこない（同期）。待つのは呼んだ側"),
        "batch_create": (ME, [("batch_demo.py", 'requests = [{"custom_id"', "batch = client.messages.batches.create(")],
                         "custom_id は自分で付ける目印。結果を元の依頼に戻すのに使う"),
        "batch_id":     (ME, [("batch_demo.py", "batch = client.messages.batches.create(", None)],
                         "返ってくるのは預かり証（batch id）だけ。答えはまだ無い"),
        "waiting":      (ME, [("batch_demo.py", 'while batch.processing_status != "ended":', "batch = client.messages.batches.retrieve(")]),
        "batch_ask":    (ME, [("batch_demo.py", 'while batch.processing_status != "ended":', "batch = client.messages.batches.retrieve(")],
                         "終わっても向こうからは知らせてこない。自分のコードが約5秒ごとに聞きに行く（ポーリング）"),
        "batch_poll":   (ME, [("batch_demo.py", 'while batch.processing_status != "ended":', "batch = client.messages.batches.retrieve(")],
                         "retrieve() で分かるのは状態と件数だけ。答えは ended になってから results() で取る"),
        "batch_result": (ME, [("batch_demo.py", "for i, r in enumerate(client.messages.batches.results(", "ev.update(bad=True, title=f\"{i + 1}件目：custom_id={r.custom_id} は {r.result.type}")],
                         "1件ずつ流れてくる。type は succeeded / errored / canceled / expired"),
        "order":        (ME, [("batch_demo.py", "submitted = list(ids)", "got.append(r.custom_id)")]),
        "job_done":     (ME, [("batch_demo.py", "def cost(usage", "return usd *")], "費用は usage から計算。バッチは 50%"),
        "summary":      (ME, [("batch_demo.py", "def cost(usage", "return usd *")]),
    },
    # /tools ページ（agent_tools.py）：組み込みツール＋ MCP サーバー（issue_mcp_server.py）。ファイルはサンドボックスのコピー
    "tools": {
        "prepare":      (ME, [("agent_tools.py", "def make_sandbox(", "return box, home")],
                         "毎回まっさらな一時フォルダにテンプレート（app/tools_lab/mini_shop/）をコピーする"),
        "precheck":     (ME, [("agent_tools.py", "def run_tests(", '"passed": r.returncode == 0}'),
                              ("tools_lab/mini_shop/tests/test_cart.py", "def test_total_with_discount", "self.assertEqual(cart.total(), 900)")],
                         "Claude ではなく自分のコードが実行した確認。900 円のはずが 810 円になって失敗する"),
        "sdk_query":    (ME, [("agent_tools.py", "return ClaudeAgentOptions(", '"CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "1"}', 1),
                              ("agent_tools.py", "async for msg in query(prompt=prompt", None)],
                         "tools=[...] で使える組み込みツールを6つに絞り、cwd をサンドボックスにする。ここから先は SDK（中の Claude Code）が回す"),
        "mcp_start":    (SDKIN, [("agent_tools.py", "def stdio_config(", '"args": [str(HERE / "issue_mcp_server.py")]}')],
                         "Claude Code がこのコマンドで子プロセスを起動し、stdio で initialize → tools/list を送る"),
        "mcp_list":     (ME, [("issue_mcp_server.py", "async def list_tools(", "for d in DEFS"),
                              ("issue_mcp_server.py", "async def list_resources(", "for i in ISSUES.values()")],
                         "別プロセスで動くコード。ツール（操作）とリソース（読む材料）の一覧を答える"),
        "think":        (SDKIN, [], "Claude の文章。AssistantMessage の TextBlock として流れてくる"),
        "tool_use":     (ME, [("agent_tools.py", "elif isinstance(msg, AssistantMessage):", "flush([b.id for b in uses])")],
                         "Claude API の返事（tool_use）を SDK が AssistantMessage で流してくる。自分のコードは読んで描くだけ"),
        "hook_pre":     (ME, [("agent_tools.py", "async def guard(input_data", "ok, reason = check(box, name, t)"),
                              ("agent_tools.py", "def check(box, tool_name", 'return False, f"{tool_name} はこの練習では使わせないツールです"')],
                         "実行の直前に SDK が呼ぶ。check() でサンドボックスの外・許可リスト外を調べる"),
        "hook_allow":   (ME, [("agent_tools.py", "return {}                                              # 🟧 空の dict", None)]),
        "denied":       (ME, [("agent_tools.py", 'return {"hookSpecificOutput": {                    # 🟧', "}}"),
                              ("agent_tools.py", "SAFE_BASH = [", "SAFE_BASH_RE = ")],
                         "deny を返すと実行されない。理由の文が tool_result（is_error）として Claude に返る"),
        "exec":         (SDKIN, [("agent_tools.py", 'BUILTIN = ["Read"', None)],
                         "ツールを実行するのは Claude Code。自分のコードには実行する行が無い"),
        "effect_glob":  (SDKIN, [("agent_tools.py", 'if name == "Glob":', '"matched": [rel(f)')],
                         "Glob の実行は Claude Code の中。自分のコードは PostToolUse の tool_response（filenames）を読んで描いているだけ"),
        "effect_grep":  (SDKIN, [("agent_tools.py", 'if name == "Grep":', '"hits": hits, "hits_source": source}'),
                              ("tools_lab/mini_shop/shop/config.py", "DISCOUNT_RATE", None)],
                         "Grep は中身を探す。files_with_matches（既定）だとファイル名だけが返るので、行番号は自分のコードが探し直している"),
        "effect_read":  (SDKIN, [("tools_lab/mini_shop/shop/cart.py", "def total(self):", "return round(self.apply_discount(discounted))")],
                         "サンドボックスに写す前の元ファイル（テンプレート）。バグはここ：apply_discount を2回呼んでいる"),
        "effect_edit":  (SDKIN, [("tools_lab/mini_shop/shop/cart.py", "def total(self):", "return round(self.apply_discount(discounted))")],
                         "Edit は old_string がちょうど1か所だけ一致したときに new_string へ置き換える。直すのはサンドボックスのコピー（このテンプレートは変わらない）"),
        "effect_write": (SDKIN, [("agent_tools.py", 'if tool_name in ("Read", "Write", "Edit"):', 'return True, "サンドボックスの中のファイル"')],
                         "Write はファイルを丸ごと書く（無ければ作る）。自分のコードは事前に path がサンドボックスの中かを確かめただけ"),
        "effect_bash":  (SDKIN, [("agent_tools.py", "def check_bash(", 'return True, "許可リストにある安全なコマンド"'),
                              ("tools_lab/mini_shop/tests/test_cart.py", "def test_total_with_discount", "self.assertEqual(cart.total(), 900)")],
                         "コマンドを実行するのは Claude Code（cwd はサンドボックス）。許可リストに完全一致したものだけ通している"),
        "result_back":  (SDKIN, [("issue_mcp_server.py", "async def call_tool(", "is_error=\"error\" in out,")],
                         "組み込みツールなら Claude Code の中で結果ができる。MCP ならこのサーバーの CallToolResult が結果"),
        "hook_post":    (ME, [("agent_tools.py", "async def record(input_data", "eff = effect_of(box, name, t, resp, error)"),
                              ("agent_tools.py", "hooks = {                                                  # 🟧", '"PostToolUseFailure": [HookMatcher(hooks=[record])],')],
                         "実行の直後に SDK が呼ぶ。tool_response（失敗なら error）を読んで、この画面に描いている"),
        "tool_result":  (SDKIN, [], "tool_result を履歴に積んで次の Claude API 呼び出しで送るのは Claude Code。自分のコードはない"),
        "result":       (ME, [("agent_tools.py", "elif isinstance(msg, ResultMessage):", '"permission_denials": msg.permission_denials}})')],
                         "最後に1回だけ届く。周回数・費用・最後の文章"),
        "finalcheck":   (ME, [("agent_tools.py", "after = run_tests(box)", None), ("agent_tools.py", "def run_tests(", '"passed": r.returncode == 0}')],
                         "Claude の報告をうのみにせず、自分のコードでもう一度テストした"),
        "summary":      (ME, [("agent_tools.py", "summary = {", '"order": [label(e["tool"]) for e in log],')]),
    },
    # サブエージェント：コーディネーターが担当に振る。ここに無い kind は "mcp"（組み合わせ時）か "sdk" の表を使う
    "sub": {
        "sdk_query":   (ME, [("agent_subagents.py", "return ClaudeAgentOptions(", '"CLAUDE_CODE_DISABLE_BACKGROUND_TASKS"'),
                             ("agent_subagents.py", "def coordinator(", 'tools=[f"{DELEGATE}(')],
                        "メインの Claude をコーディネーターとして動かし、Agent ツール（委任）だけを持たせる"),
        "delegate":    (SDKIN, [("agent_subagents.py", "COORDINATOR_RULES = (", '"担当同士は直接やりとりできません')],
                        "Claude（コーディネーター）が Agent ツールを頼んだ。prompt を書いたのは Claude。担当に渡るのはこの文字列だけ"),
        "sub_prompt":  (ME, [("agent_subagents.py", '"order_checker": AgentDefinition(', 'model="inherit", background=False,')],
                        "担当の文脈＝この prompt（担当のシステムプロンプト）＋ コーディネーターの依頼文。tools= で使えるツールを絞る"),
        "sub_return":  (SDKIN, [], "担当の最後の文章を、Agent ツールの tool_result としてコーディネーターに返すのは SDK（Claude Code）。自分のコードはない"),
        "hook":        (ME, [("agent_sdk.py", "async def guard(input_data", "return {}   # 🟧"),
                             ("agent_subagents.py", 'hooks = {"PreToolUse": [HookMatcher(', "hooks=[make_guard")],
                        "担当の中のツール呼び出しにも、同じフックが掛かる（入力の agent_type に担当名が入る）"),
    },
}


def _extract(path, start, end=None, extra=0, before=0):
    """ファイルから [開始の目印の行 - before, 終了の目印の行 + extra] を抜き出す。コメントだけの行は飛ばす（行番号は本物のまま）。"""
    lines = (ROOT / path).read_text().splitlines()
    i = next(k for k, l in enumerate(lines) if start in l)
    j = i if end is None else next(k for k in range(i, len(lines)) if end in lines[k])
    i = max(i - before, 0)
    j = min(j + extra, len(lines) - 1)
    rows = [[k + 1, lines[k]] for k in range(i, j + 1) if lines[k].strip() and not lines[k].strip().startswith("#")]
    return {"path": f"app/{path}", "start": i + 1, "end": j + 1, "lines": rows}


def code_refs():
    out = {}
    for mode, table in CODE_REFS.items():
        out[mode] = {}
        for kind, (who, ranges, *note) in table.items():
            try:
                out[mode][kind] = {"who": who, "note": note[0] if note else "",
                                   "ranges": [_extract(*r) for r in ranges]}
            except (StopIteration, OSError) as e:   # 目印が見つからない＝ファイルが変わった。画面には出さずに知らせる
                print(f"⚠ code_refs: {mode}.{kind} の目印が見つかりません: {e!r}", file=sys.stderr)
    for mode in out.values():
        if "sql" in mode:
            mode["rows"] = mode["sql"]      # DB の行が返る矢印も、同じ箇所を指す
    return out


def code_lines():
    """自分が書いたコードの行数（空行・コメント・docstring を除く）。API 版のループと SDK 版を比べる。"""
    import inspect, agent
    count = lambda *fs: sum(1 for f in fs for l in inspect.getsource(f).splitlines()
                            if l.strip() and not l.strip().startswith(("#", '"""')))
    try:
        import agent_sdk as s
    except ImportError:
        return None
    parts = {"query を回す": s.run_once, "ツール登録": s.make_tool, "フック": s.make_guard, "設定": s.build_options}
    return {"api": count(agent.run_once), "sdk": count(*parts.values()),
            "sdk_detail": "・".join(f"{k} {count(f)}" for k, f in parts.items())}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}")

    def _batch_run(self, body):
        """/batch ページ：2つの仕事を、選んだ方式（realtime / batch）で実際に流す。"""
        import batch_demo
        assign = {j: ("batch" if body.get(j) == "batch" else "realtime") for j in batch_demo.JOBS}
        if not BATCH_LOCK.acquire(blocking=False):
            return self._json({"error": "前の比べっこがまだ動いています（バッチは数分かかることがあります）"}, 409)
        try:
            self.send_response(200)
            self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()

            def emit(ev):
                ev.setdefault("code_mode", "batch")
                self.wfile.write((json.dumps(ev, ensure_ascii=False, default=str) + "\n").encode())
                self.wfile.flush()

            try:
                batch_demo.run(assign, emit, _anthropic_client())
            except (BrokenPipeError, ConnectionResetError):
                print("batch: ブラウザが閉じられたので待つのをやめた（バッチは Anthropic 側で続く）", file=sys.stderr)
            except Exception as e:
                emit({"kind": "error", "title": f"エラー：{type(e).__name__}", "json": {"error": str(e)}})
        finally:
            BATCH_LOCK.release()

    def _tools_run(self, body):
        """/tools ページ：組み込みツール＋ MCP の実走（agent_tools.py）。サンドボックスは毎回作り直す。"""
        import agent_tools
        prompt = (body.get("prompt") or "").strip()[:2000] or agent_tools.DEFAULT_PROMPT
        if not TOOLS_LOCK.acquire(blocking=False):
            return self._json({"error": "前の実走がまだ動いています"}, 409)
        try:
            self.send_response(200)
            self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()

            def emit(ev):
                ev.setdefault("code_mode", "tools")
                self.wfile.write((json.dumps(ev, ensure_ascii=False, default=str) + "\n").encode())
                self.wfile.flush()

            try:
                agent_tools.run(prompt, emit)
            except (BrokenPipeError, ConnectionResetError):
                print("tools: ブラウザが閉じられた", file=sys.stderr)
            except Exception as e:
                emit({"kind": "error", "title": f"エラー：{type(e).__name__}", "json": {"error": str(e)}})
        finally:
            TOOLS_LOCK.release()

    def do_GET(self):
        if self.path in ("/", "/index.html", "/batch", "/tools"):
            body = {"/batch": BATCH_PAGE, "/tools": TOOLS_PAGE}.get(self.path, PAGE).read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/api/batch/jobs":        # /batch ページの「依頼の中身」
            import batch_demo
            self._json(batch_demo.describe())
        elif self.path == "/api/tools/info":        # /tools ページの初期表示（テンプレートのファイル・既定の依頼）
            import agent_tools
            self._json({"default_prompt": agent_tools.DEFAULT_PROMPT, "safety_prompt": agent_tools.SAFETY_PROMPT,
                        "search_prompt": agent_tools.SEARCH_PROMPT,
                        "files": agent_tools.snapshot(agent_tools.TEMPLATE), "builtin": agent_tools.BUILTIN,
                        "mcp_tools": [agent_tools.FULL(n) for n in agent_tools.MCP_TOOLS], "model": agent_tools.MODEL,
                        "max_turns": agent_tools.MAX_TURNS, "max_budget_usd": agent_tools.MAX_BUDGET_USD,
                        "safe_bash": agent_tools.SAFE_BASH})
        elif self.path == "/api/info":
            import agent
            from infra import db
            self._json({"code_lines": code_lines(), "code_refs": code_refs(), "user_msg": agent.USER_MSG, "requester_email": db.requester()["email"], "family_name": db.requester()["family_name"],
                        "model": agent.MODEL, "guards": GUARDS,
                        "guard": STATE["chat"].guard if STATE["chat"] else "none"})
        else:
            self.send_error(404)

    def do_POST(self):
        if self.path == "/api/reset":
            body = self._body()
            guard = body.get("guard", "none")
            if guard not in GUARDS:
                return self._json({"error": f"guard は {list(GUARDS)} のどれか"}, 400)
            with LOCK:
                chat = CHATS[str(body.get("tab", ""))] = Chat(guard, bool(body.get("structured")), bool(body.get("verify_email")),
                                     bool(body.get("form_verify")), bool(body.get("sdk")),
                                     bool(body.get("ext_mcp")), bool(body.get("subagents")))
            return self._json({"ok": True, "guard": guard, "structured": chat.structured, "sdk": chat.sdk,
                               "ext_mcp": chat.ext_mcp, "subagents": chat.subagents})
        if self.path == "/api/batch/run":
            return self._batch_run(self._body())
        if self.path == "/api/tools/run":
            return self._tools_run(self._body())
        if self.path not in ("/api/send", "/api/verify"):
            return self.send_error(404)

        body = self._body()
        text = (body.get("text") or body.get("email") or "").strip()
        if not text:
            return self._json({"error": "入力が空です"}, 400)
        if not LOCK.acquire(blocking=False):
            return self._json({"error": "前の発言を処理中です"}, 409)
        try:
            tab = str(body.get("tab", ""))
            if tab not in CHATS:
                CHATS[tab] = Chat("none")
            STATE["chat"] = CHATS[tab]
            self.send_response(200)
            self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()

            def emit(ev):
                self.wfile.write((json.dumps(ev, ensure_ascii=False, default=str) + "\n").encode())
                self.wfile.flush()

            try:
                if self.path == "/api/verify":
                    STATE["chat"].verify(text, emit)
                else:
                    STATE["chat"].send(text, emit)
            except Exception as e:      # API エラーなども画面に出す
                emit({"kind": "error", "title": f"エラー：{type(e).__name__}", "json": {"error": str(e)}})
        finally:
            LOCK.release()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8765)
    a = ap.parse_args()
    load_env_file()
    if not os.environ.get("ANTHROPIC_API_KEY"):
        sys.exit("ANTHROPIC_API_KEY が未設定です（環境変数か リポジトリ直下の .env.local に入れてください）。")
    from infra import db
    db.on_query(_on_sql)
    srv = ThreadingHTTPServer(("127.0.0.1", a.port), Handler)
    print(f"見える化サポートチャット： http://127.0.0.1:{a.port}   （Ctrl+C で終了）")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
