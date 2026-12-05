"""agent_sdk.py の「外部 MCP サーバー」版。ツールを別プロセス（shop_mcp_server.py）に出す。

  見える化チャット（chat_server.py）の「外部MCP」から使う。単体では動かさない。

■ agent_sdk.py との違い（ここだけ見れば分かる）
  agent_sdk.py（SDK in-process MCP）            agent_mcp.py（外部 MCP サーバー）
  ─────────────────────────────────────────  ─────────────────────────────────────────
  mcp_servers={"shop": SHOP}                  mcp_servers={"shop": STDIO の設定}
  （@tool 関数を同じプロセスに登録）           （起動コマンドだけ渡す。Claude Code が別プロセスで起動）
  本人確認済みかは @tool 関数の中で記録        関数がこのプロセスに無いので、PostToolUse フック
                                             （ツール実行の直後に SDK が呼ぶ）で結果を読んで記録
  A 関門＝PreToolUse フック                   同じ（agent_sdk.make_guard をそのまま使う）

■ コメント内の凡例
  🟧 = Anthropic の仕様（SDK）で固定された名前 / 🟦 = 自分で決めた名前
"""
import json, os, pathlib, sys
from claude_agent_sdk import ClaudeAgentOptions, HookMatcher   # 🟧 Agent SDK
import agent_sdk                                  # 🟦 A 関門・設定フォルダ・記録（state）は SDK 版と共有
from agent_sdk import SERVER, FULL, short, EMPTY_HOME, make_guard, _notify
import tools
from agent import MODEL, MAX_TURNS, BASE_SYSTEM, PROMPT_GUARD

HERE = pathlib.Path(__file__).resolve().parent


def stdio_config(sql_log=None):
    """外部 MCP サーバーの起動方法。🟧 McpStdioServerConfig の形（type / command / args / env）"""
    return {
        "type": "stdio",                                 # 🟧 標準入出力で話すサーバー
        "command": sys.executable,                       # 🟦 いま動いている Python（mcp パッケージ入り）で
        "args": [str(HERE / "shop_mcp_server.py")],      # 🟦 shop_mcp_server.py を起動させる
        "env": {"SHOP_SQL_LOG": sql_log or "",           # 🟦 SQL の記録先（見える化のため）
                "SHOP_STRUCTURED": "1" if tools.STRUCTURED_ERRORS else "0"},
    }


def read_new_sql():
    """別プロセスが追記した SQL のうち、まだ読んでいない行だけを返す（state に読んだ位置を覚える）。"""
    path = agent_sdk.state.get("sql_log")
    if not path or not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as f:
        f.seek(agent_sdk.state.get("sql_pos", 0))
        lines = f.readlines()
        agent_sdk.state["sql_pos"] = f.tell()
    return [json.loads(l) for l in lines if l.strip()]


def _parse(resp):
    """MCP の結果（content ブロックの並び or 文字列）から、ツールが返した dict を取り出す。"""
    if isinstance(resp, dict) and "content" in resp:
        resp = resp["content"]
    if isinstance(resp, list):
        resp = "".join(b.get("text", "") for b in resp if isinstance(b, dict))
    try:
        out = json.loads(resp)
        return out if isinstance(out, dict) else {"result": out}
    except (TypeError, ValueError):
        return {"error": str(resp)}


# ── PostToolUse フック：ツールが別プロセスで終わった直後に SDK が呼ぶ ──────────
# 🟧 PostToolUse … ツール実行が成功した直後 / PostToolUseFailure … isError で返ってきた直後
# 🟧 tool_response（成功）か error（失敗）に、MCP サーバーの返事が入っている
async def record_result(input_data, tool_use_id, context):
    name = short(input_data["tool_name"])
    failed = input_data["hook_event_name"] == "PostToolUseFailure"
    out = _parse(input_data.get("error") if failed else input_data.get("tool_response"))
    st = agent_sdk.state
    if name == "get_customer" and out.get("verified"):
        st["verified_id"] = out["customer_id"]           # A 関門の判定材料を記録（SDK 版では @tool 関数の中でやっていた）
    if name == "process_refund" and out.get("refunded"):
        st["refunds"].append(out)
    _notify("post", name=name, input=input_data["tool_input"], output=out, is_error=failed,
            sql=read_new_sql(), agent=input_data.get("agent_type"))
    return {}                                            # 🟧 口出ししない


def hooks(guard: str):
    """PreToolUse（A 関門）と PostToolUse（結果の記録）。matcher で shop のツールだけに絞る。"""
    only_shop = f"{FULL('')}.*"                          # 🟧 matcher はツール名の正規表現
    return {
        "PreToolUse":         [HookMatcher(matcher=only_shop, hooks=[make_guard(guard == "programmatic")])],
        "PostToolUse":        [HookMatcher(matcher=only_shop, hooks=[record_result])],
        "PostToolUseFailure": [HookMatcher(matcher=only_shop, hooks=[record_result])],
    }


def build_options(guard: str, sql_log=None) -> ClaudeAgentOptions:
    agent_sdk.state["sql_log"] = sql_log          # 読んだ位置（sql_pos）は会話をまたいで覚えておく
    agent_sdk.state.setdefault("sql_pos", 0)
    return ClaudeAgentOptions(
        model=MODEL,
        system_prompt=PROMPT_GUARD if guard == "prompt" else BASE_SYSTEM,
        max_turns=MAX_TURNS,
        mcp_servers={SERVER: stdio_config(sql_log)},      # 🟧 ★ここだけが違う：関数ではなく「起動コマンド」を渡す
        tools=[],                                         # 🟧 Claude Code の標準ツールは全部切る
        allowed_tools=[FULL(d["name"]) for d in tools.DEFS],   # 🟧 mcp__shop__* は確認なしで実行してよい
        hooks=hooks(guard),
        setting_sources=[],                               # 🟧 自分の ~/.claude の設定を読ませない
        strict_mcp_config=True,                           # 🟧 .mcp.json など他の MCP 設定も読ませない
        env={"CLAUDE_CONFIG_DIR": EMPTY_HOME},            # 🟧 ログイン中のメールを文脈に入れさせない
    )
