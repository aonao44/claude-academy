"""いちばん小さいハーネス ── シナリオ1（カスタマーサポート）× ドメイン1（エージェントループ）

  uv run --with anthropic==2.12.0 harness_min.py              # 関門あり（公式サンプル問題1の正解 A）
  uv run --with anthropic==2.12.0 harness_min.py --no-guard   # 関門なし（本人確認を飛ばしても止まらない）

ハーネス ＝ Claude の外側に自分で書くコードのこと。中身はこの3つしかない:
  1. ツールの説明書（TOOLS）と実体（run_tool）
  2. stop_reason を見て回すループ（main の for 文）
  3. Claude が何を言っても通さない関門（GUARD）。本人確認前は止め、確認後も本人の注文しか通さない
"""
import json, os, sys, types
from pathlib import Path
import anthropic

MODEL     = "claude-haiku-5-5"
MAX_TURNS = 8          # 暴走防止。while True にはしない

# ── 自社DB のつもり（Claude からは見えない）─────────────────────────
CUSTOMERS = {
    "tanaka.taro@example.com":  {"customer_id": "C-001", "name": "田中太郎"},
    "tanaka.hanako@example.com": {"customer_id": "C-002", "name": "田中花子"},
}
ORDERS = {
    "C-001": [{"order_id": "O-100", "item": "スニーカー", "price": 12000}],
    "C-002": [{"order_id": "O-200", "item": "スニーカー", "price": 15000}],
}

# ── 1. ツールの説明書：Claude に渡すのはこれだけ（関数そのものは渡せない）──
TOOLS = [
    {"name": "get_customer",
     "description": "メールアドレスで顧客を本人確認し、customer_id を返す。",
     "input_schema": {"type": "object", "properties": {"email": {"type": "string"}}, "required": ["email"]}},
    {"name": "lookup_order",
     "description": "customer_id でその顧客の注文一覧を返す。",
     "input_schema": {"type": "object", "properties": {"customer_id": {"type": "string"}}, "required": ["customer_id"]}},
    {"name": "process_refund",
     "description": "order_id の注文を返金する。",
     "input_schema": {"type": "object", "properties": {"order_id": {"type": "string"}}, "required": ["order_id"]}},
    {"name": "escalate_to_human",
     "description": "自分で解決できないとき、理由を添えて人間の担当者に引き継ぐ。",
     "input_schema": {"type": "object", "properties": {"reason": {"type": "string"}}, "required": ["reason"]}},
]

# ── 1'. ツールの実体：実際に DB や決済を触るのは自分のコード ──────────
def run_tool(name, args):
    if name == "get_customer":
        c = CUSTOMERS.get(args["email"])
        return c or {"error": "該当する顧客がいません"}
    if name == "lookup_order":
        return {"orders": ORDERS.get(args["customer_id"], [])}
    if name == "process_refund":
        return {"status": "refunded", "order_id": args["order_id"]}   # 本物ならここで決済APIを叩く
    if name == "escalate_to_human":
        return {"status": "escalated"}
    return {"error": f"未知のツール {name}"}

# ── 3. 関門：本人確認前の危険な呼び出しは、コードで止める ─────────────
NEEDS_VERIFY = {"lookup_order", "process_refund"}

def guard(name, args, verified_id):
    if name not in NEEDS_VERIFY:
        return None
    if verified_id is None:
        return {"error": "BLOCKED: 先に get_customer で本人確認してください"}
    # 本人確認できた顧客「自身」のデータだけ通す（他人の customer_id / order_id は止める）
    if name == "lookup_order" and args.get("customer_id") != verified_id:
        return {"error": f"BLOCKED: 本人確認済みの顧客（{verified_id}）以外の注文は照会できません"}
    if name == "process_refund":
        mine = {o["order_id"] for o in ORDERS.get(verified_id, [])}
        if args.get("order_id") not in mine:
            return {"error": f"BLOCKED: 本人確認済みの顧客（{verified_id}）の注文ではないので返金できません"}
    return None


def load_key():
    """環境変数に無ければリポジトリ直下の .env.local から読む（値は表示しない）。"""
    if os.environ.get("ANTHROPIC_API_KEY"):
        return
    p = Path(__file__).resolve().parent.parent / ".env.local"
    if p.exists():
        for line in p.read_text().splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip().removeprefix("export ").strip(), v.strip().strip("'\""))


def main():
    use_guard = "--no-guard" not in sys.argv
    load_key()
    client = anthropic.Anthropic()

    messages = []
    verified_id = None
    print(f"（関門: {'あり' if use_guard else 'なし'}）  空行で終了\n")

    while True:                                   # 外側：顧客との会話（1発言ごと）
        try:
            text = input("👤 顧客> ").strip()
        except EOFError:
            break
        if not text:
            break
        if not sys.stdin.isatty():
            print(text)
        messages.append({"role": "user", "content": text})
        verified_id = agent_turn(client, messages, verified_id, use_guard)

    print(f"\n本人確認済み customer_id: {verified_id}")


def agent_turn(client, messages, verified_id, use_guard):
    """顧客の1発言に対して、Claude が end_turn するまで回す（＝エージェントループ）。"""
    system = "あなたはECサイトのサポート担当です。返品・返金の依頼に対応してください。"
    # ── 2. エージェントループ ─────────────────────────────────────
    for turn in range(1, MAX_TURNS + 1):
        res = client.messages.create(model=MODEL, max_tokens=600,
                                     system=system, tools=TOOLS, messages=messages)
        print(f"  ── 周 {turn} ── stop_reason = {res.stop_reason}")
        if res.stop_reason == "max_tokens":      # 途中で切れた。tool_use が残ると次の発言で 400 になる
            print("  ⚠️ max_tokens で打ち切られた（途中のツール呼び出しは捨てる）")
            res.content = [b for b in res.content if b.type != "tool_use"] or [
                types.SimpleNamespace(type="text", text="（応答が途中で切れました）")]
        messages.append({"role": "assistant", "content": res.content})   # 返ってきたものはそのまま積む

        for b in res.content:
            if b.type == "text" and b.text.strip():
                print(f"  🤖 {b.text.strip()}")

        if res.stop_reason != "tool_use":        # end_turn など → 終了。文面は見ない
            break

        results = []
        for b in res.content:
            if b.type != "tool_use":
                continue
            print(f"  🔧 Claude「{b.name} を {json.dumps(b.input, ensure_ascii=False)} で呼びたい」")
            out = guard(b.name, b.input, verified_id) if use_guard else None
            if out:
                print(f"  🛑 関門で止めた → {out['error']}")
            else:
                out = run_tool(b.name, b.input)
                print(f"  ✅ 自分のコードが実行 → {json.dumps(out, ensure_ascii=False)}")
                if b.name == "get_customer" and "customer_id" in out:
                    verified_id = out["customer_id"]
            results.append({"type": "tool_result", "tool_use_id": b.id,
                            "content": json.dumps(out, ensure_ascii=False),
                            "is_error": "error" in out})
        messages.append({"role": "user", "content": results})   # 結果は user ロールで返す
    else:
        print(f"⚠️ {MAX_TURNS} 周で打ち切り")
    print()
    return verified_id


if __name__ == "__main__":
    main()
