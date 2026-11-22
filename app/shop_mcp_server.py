"""外部 MCP サーバー ── tools.py の4本を「別プロセスのサーバー」として出す版。

  （ふつうは自分で起動しない。Claude Code（Agent SDK の中）が子プロセスとして起動し、
    標準入出力 stdio で JSON-RPC をやりとりする。agent_mcp.py の STDIO を参照）
  手で動かして確かめるなら（app/ から。何も表示されずに入力待ちになれば正常。Ctrl+C で終了）:
  uv run --with mcp python shop_mcp_server.py

■ agent_sdk.py（SDK in-process MCP）との違い
  agent_sdk.py                                 shop_mcp_server.py（このファイル）
  ───────────────────────────────────────────  ───────────────────────────────────────────
  @tool 関数はバックエンドと同じプロセスにある   ツールの中身は別プロセス。バックエンドには無い
  SDK がプロセス内で直接呼ぶ                   Claude Code が stdio 越しに JSON-RPC で頼みに来る
  create_sdk_mcp_server で箱を作る             mcp パッケージの Server で本物の MCP サーバーを作る
  ツール一覧は SDK に渡した時点で決まる        起動直後に Claude Code が tools/list で聞きに来る

■ 流れ（Claude Code から見て）
  起動 → initialize → tools/list（何のツールがあるか聞く）→ tools/call（実行してと頼む）… を繰り返す

■ SQL の見える化
  SQL はこのプロセスの中で走るので、見える化チャット（chat_server.py）からは直接見えない。
  環境変数 SHOP_SQL_LOG にファイルの場所が入っていたら、SQL を1本ごとに JSON 1行で追記する。
  チャット側は PostToolUse フックでその続きを読み、矢印にする（agent_mcp.py の read_new_sql）。
  ※ stdout は JSON-RPC 専用。print すると通信が壊れるので、記録はファイルに書く。

■ コメント内の凡例
  🟧 = 仕様（MCP / mcp パッケージ）で固定された名前。綴りを変えると動かない
  🟦 = 自分で決めた名前
"""
import json, os, pathlib, sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))   # どこから起動されても tools.py を読めるように

import anyio
from mcp import types                                   # 🟧 MCP のメッセージの型
from mcp.server.lowlevel import Server                  # 🟧 低レベル API（説明書 DEFS をそのまま渡せる）
from mcp.server.stdio import stdio_server               # 🟧 stdio で話すための口

import tools                                            # 🟦 中身は agent.py・agent_sdk.py と同じ関数
from infra import db

tools.STRUCTURED_ERRORS = os.environ.get("SHOP_STRUCTURED") == "1"   # 🟦 画面の「構造化エラー」を引き継ぐ
SQL_LOG = os.environ.get("SHOP_SQL_LOG")                # 🟦 SQL の記録先（見える化チャットが渡す）


def _log_sql(sql, params, rows):
    """SQL を1本実行するたびに、JSON 1行を追記する（別プロセスのチャットが読む）。"""
    with open(SQL_LOG, "a", encoding="utf-8") as f:
        f.write(json.dumps({"sql": " ".join(sql.split()), "params": params, "rows": rows},
                           ensure_ascii=False, default=str) + "\n")


if SQL_LOG:
    db.on_query(_log_sql)


# ── tools/list：Claude Code が「何のツールがある？」と聞きに来る ──────────
# 🟧 戻り値は ListToolsResult。名前・説明文・入力の形は tools.py の DEFS をそのまま使う
async def list_tools(ctx, params):
    return types.ListToolsResult(tools=[
        types.Tool(name=d["name"], description=d["description"], input_schema=d["input_schema"])
        for d in tools.DEFS
    ])


# ── tools/call：Claude Code が「このツールをこの引数で実行して」と頼みに来る ──
# 🟧 params.name がツール名、params.arguments が Claude の決めた引数（dict）
async def call_tool(ctx, params):
    name, args = params.name, params.arguments or {}
    if name not in tools.IMPL:
        out = {"error": f"ツール {name} はありません"}
    else:
        try:
            out = tools.IMPL[name](**args)                # 中身は tools.py の関数そのまま
        except TypeError as e:
            out = {"error": f"引数が不正です: {e}"}
    # 🟧 戻り値は CallToolResult。content が tool_result の中身になる
    # 🟧 isError=True（Python では is_error）で「失敗した」と Claude に伝える。MCP のエラーの返し方
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=json.dumps(out, ensure_ascii=False))],
        is_error="error" in out,
    )


# 🟦 "shop" はサーバーの名前。Claude からは mcp__shop__<ツール名> に見える（agent_mcp.py の mcp_servers のキー）
SERVER = Server("shop", on_list_tools=list_tools, on_call_tool=call_tool)


async def main():
    async with stdio_server() as (read, write):          # 🟧 標準入出力を JSON-RPC の通り道にする
        await SERVER.run(read, write, SERVER.create_initialization_options())


if __name__ == "__main__":
    anyio.run(main)
