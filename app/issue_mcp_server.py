"""課題管理の MCP サーバー ── 組み込みツールの見える化（tools.html・agent_tools.py）で使う、別プロセスのサーバー。

  （ふつうは自分で起動しない。Claude Code（Agent SDK の中）が子プロセスとして起動し、
    標準入出力 stdio で JSON-RPC をやりとりする。agent_tools.py の stdio_config を参照）
  手で動かして確かめるなら（app/ から。何も表示されずに入力待ちになれば正常。Ctrl+C で終了）:
  uv run --with mcp==2.3.0 python issue_mcp_server.py

■ 組み込みツールとの違い
  組み込みツール（Read・Edit・Bash など）         MCP サーバーのツール（このファイル）
  ───────────────────────────────────────────  ───────────────────────────────────────────
  Claude Code の中に最初から入っている           外の別プロセス。Claude Code が stdio で頼みに来る
  名前は Read・Bash など                         名前は mcp__<サーバー名>__<ツール名>（mcp__issues__get_issue）
  手元のファイル・コマンドを扱う                 手元に無い情報（ここでは課題管理の中身）を取ってくる

■ ツール と リソース（MCP の2つの出し方）
  ツール（tools/list・tools/call）   … 「操作」。Claude が引数を決めて呼ぶ（get_issue(issue_id="ISSUE-42")）
  リソース（resources/list・resources/read）… 「読む材料」。URI で指す（issue://ISSUE-42）。
                                       アプリ（Claude Code）や利用者が選んで文脈に入れる。ここでは同じ課題を両方で出している

■ コメント内の凡例
  🟧 = 仕様（MCP / mcp パッケージ）で固定された名前。綴りを変えると動かない
  🟦 = 自分で決めた名前
"""
import json

import anyio
from mcp import types                                   # 🟧 MCP のメッセージの型
from mcp.server.lowlevel import Server                  # 🟧 低レベル API
from mcp.server.stdio import stdio_server               # 🟧 stdio で話すための口

# 🟦 課題管理の中身（本物の課題管理システムの代わり）
ISSUES = {
    "ISSUE-42": {"id": "ISSUE-42", "title": "割引が二重にかかる", "status": "open",
                 "body": "割引が二重にかかる。10% 割引のはずが 19% 引かれる。"
                         "例：1000円のかごが 900円ではなく 810円になる。",
                 "reporter": "サポート窓口"},
    "ISSUE-43": {"id": "ISSUE-43", "title": "レシートに税込表示がほしい", "status": "open",
                 "body": "レシートの合計に「税込」と書いてほしい（急ぎではない）。", "reporter": "店長"},
}

# 🟦 ツールの説明書。🟧 キー名（name・description・input_schema）は MCP の仕様
DEFS = [
    {"name": "get_issue", "description": "課題管理から、課題1件の本文を取ってくる。issue_id は ISSUE-42 のような形。",
     "input_schema": {"type": "object", "properties": {"issue_id": {"type": "string", "description": "例：ISSUE-42"}},
                      "required": ["issue_id"]}},
    {"name": "list_issues", "description": "課題管理の、まだ閉じていない課題の一覧（id とタイトル）を返す。",
     "input_schema": {"type": "object", "properties": {}}},
]


def get_issue(issue_id):
    issue = ISSUES.get(issue_id.strip().upper())
    return issue or {"error": f"課題 {issue_id} は見つかりません", "known_ids": list(ISSUES)}


def list_issues():
    return {"issues": [{"id": i["id"], "title": i["title"]} for i in ISSUES.values() if i["status"] == "open"]}


IMPL = {"get_issue": get_issue, "list_issues": list_issues}


# ── tools/list：Claude Code が「何のツールがある？」と聞きに来る ──────────
async def list_tools(ctx, params):
    return types.ListToolsResult(tools=[
        types.Tool(name=d["name"], description=d["description"], input_schema=d["input_schema"]) for d in DEFS
    ])


# ── tools/call：Claude Code が「このツールをこの引数で実行して」と頼みに来る ──
async def call_tool(ctx, params):
    name, args = params.name, params.arguments or {}
    try:
        out = IMPL[name](**args) if name in IMPL else {"error": f"ツール {name} はありません"}
    except TypeError as e:
        out = {"error": f"引数が不正です: {e}"}
    return types.CallToolResult(                         # 🟧 content が tool_result の中身になる
        content=[types.TextContent(type="text", text=json.dumps(out, ensure_ascii=False))],
        is_error="error" in out,                         # 🟧 isError で「失敗した」と伝える
    )


# ── resources/list・resources/read：同じ課題を「読む材料」としても出す ──────
async def list_resources(ctx, params):
    return types.ListResourcesResult(resources=[
        types.Resource(name=i["id"], title=i["title"], uri=f"issue://{i['id']}", mime_type="application/json")
        for i in ISSUES.values()
    ])


async def read_resource(ctx, params):
    issue_id = str(params.uri).removeprefix("issue://")
    return types.ReadResourceResult(contents=[
        types.TextResourceContents(uri=str(params.uri), mime_type="application/json",
                                   text=json.dumps(get_issue(issue_id), ensure_ascii=False))
    ])


# 🟦 "issues" はサーバーの名前。Claude からは mcp__issues__<ツール名> に見える（agent_tools.py の mcp_servers のキー）
SERVER = Server("issues", on_list_tools=list_tools, on_call_tool=call_tool,
                on_list_resources=list_resources, on_read_resource=read_resource)


async def main():
    async with stdio_server() as (read, write):          # 🟧 標準入出力を JSON-RPC の通り道にする
        await SERVER.run(read, write, SERVER.create_initialization_options())


if __name__ == "__main__":
    anyio.run(main)
