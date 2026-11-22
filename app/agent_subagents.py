"""agent_sdk.py の「サブエージェント」版。コーディネーター1人が、専門の担当に仕事を振る。

  見える化チャット（chat_server.py）の「サブエージェント」から使う。単体では動かさない。

■ 形：ハブ＆スポーク（hub-and-spoke）
              ┌──> 注文調査担当（get_customer・lookup_order：読むだけ）
  コーディネーター ─┼──> 返金担当（process_refund だけ）
  （ツールは Agent だけ）└──> エスカレーション担当（escalate_to_human だけ）
  ・担当同士は話さない。結果はいつもコーディネーターにだけ返る
  ・担当はコーディネーターの会話履歴を見られない。渡るのは Agent ツールの prompt の文字列だけ
    → コーディネーターは、担当に必要な事実（メール・customer_id・order_id）を prompt に書き写す必要がある
  ・各担当には必要なツールだけ渡す（最小権限）。返金担当は顧客を調べられないし、注文調査担当は返金できない

■ agent_sdk.py との違い
  agent_sdk.py                                 agent_subagents.py（このファイル）
  ───────────────────────────────────────────  ───────────────────────────────────────────
  Claude 1人が4本のツールを全部持つ             コーディネーターは Agent ツール（委任）だけ
                                               ツールは担当ごとに AgentDefinition の tools で絞る
  A 関門＝PreToolUse フック                    同じ。担当の中のツール呼び出しにもフックは効く
                                               （入力に agent_type＝どの担当か が入ってくる）

■ コメント内の凡例
  🟧 = Anthropic の仕様（SDK）で固定された名前 / 🟦 = 自分で決めた名前
"""
from claude_agent_sdk import ClaudeAgentOptions, AgentDefinition, HookMatcher   # 🟧 Agent SDK
import agent_sdk, agent_mcp
from agent_sdk import SERVER, SHOP, FULL, EMPTY_HOME, make_guard
from agent import MODEL, MAX_TURNS, BASE_SYSTEM, PROMPT_GUARD

DELEGATE = "Agent"     # 🟧 サブエージェントに仕事を振るツールの名前（古い版の Claude Code では "Task"）

# 🟦 画面に出す呼び名（キーは AgentDefinition の名前。英数字にしておく）
LABELS = {"coordinator": "コーディネーター", "order_checker": "注文調査担当",
          "refund_agent": "返金担当", "escalation": "エスカレーション担当"}

# ── 専門の担当（サブエージェント）────────────────────────────────
# 🟧 AgentDefinition(description=いつ使うか, prompt=担当のシステムプロンプト, tools=使ってよいツール)
# 🟦 description はコーディネーターが「どの担当に振るか」を決めるのに読む。prompt は担当本人だけが読む
AGENTS = {
    "order_checker": AgentDefinition(
        description="注文調査担当。顧客の本人確認と注文の調査をする（読み取り専用。返金はできない）。"
                    "顧客のメールアドレス・名乗った名前・探している商品を prompt に書いて渡すこと。",
        prompt="あなたは注文調査担当です。まず get_customer で本人確認し、確認できたら lookup_order を "
               "customer_id で呼んで注文を調べてください。報告には、本人確認できたか・customer_id・"
               "該当する注文の order_id・商品・金額を短く書いてください。返金はあなたの仕事ではありません。"
               "メールアドレスが分からない・本人確認できないときは、調べずにその旨を報告してください。",
        tools=[FULL("get_customer"), FULL("lookup_order")],   # 🟦 最小権限：読むツールだけ
        model="inherit", background=False,                    # 🟧 同じモデル / 🟧 終わるまで待つ（裏で走らせない）
    ),
    "refund_agent": AgentDefinition(
        description="返金担当。order_id を指定された注文の返金を実行する。"
                    "本人確認済みの customer_id と order_id を prompt に書いて渡すこと。",
        prompt="あなたは返金担当です。依頼文に書かれた order_id の返金を process_refund で実行し、"
               "結果（refund_id・金額・返金先 customer_id）を短く報告してください。"
               "order_id が書かれていなければ実行せず、その旨を報告してください。",
        tools=[FULL("process_refund")],                       # 🟦 最小権限：返金だけ。顧客は調べられない
        model="inherit", background=False,
    ),
    "escalation": AgentDefinition(
        description="エスカレーション担当。自力で解決できない案件を人間のオペレーターに引き継ぐ。",
        prompt="あなたはエスカレーション担当です。依頼文の内容を reason にして escalate_to_human を呼び、結果を報告してください。",
        tools=[FULL("escalate_to_human")],
        model="inherit", background=False,
    ),
}

COORDINATOR_RULES = (
    "\n\n【あなたの役割】あなたはコーディネーターです。自分ではお店のツールを使えません。"
    f"{DELEGATE} ツールで担当に仕事を依頼してください。"
    "本人確認・注文の調査は order_checker、返金の実行は refund_agent、解決できない案件は escalation に頼みます。"
    "担当はあなたとお客様の会話を見られません。依頼するときは、担当が必要とする事実"
    "（お客様が名乗った名前・メールアドレス・商品・customer_id・order_id）を prompt に全部書いてください。"
    "担当同士は直接やりとりできません。担当の結果はあなたに返るので、次の担当に必要な事実はあなたが渡してください。"
)


def coordinator(guard: str) -> AgentDefinition:
    """コーディネーター本人も AgentDefinition にして、使えるツールを Agent（委任）だけに絞る。"""
    system = (PROMPT_GUARD if guard == "prompt" else BASE_SYSTEM) + COORDINATOR_RULES
    return AgentDefinition(
        description="お客様の窓口。担当に仕事を振ってまとめる。",
        prompt=system,
        tools=[f"{DELEGATE}({', '.join(AGENTS)})"],   # 🟧 Agent(名前, …) ＝ 振ってよい担当をこの3人に限る
    )


def build_options(guard: str, external=False, sql_log=None) -> ClaudeAgentOptions:
    coord = coordinator(guard)
    if external:      # 外部MCP と組み合わせ：担当のツールは別プロセスの shop_mcp_server.py にある
        agent_sdk.state["sql_log"] = sql_log          # 読んだ位置（sql_pos）は会話をまたいで覚えておく
        agent_sdk.state.setdefault("sql_pos", 0)
        servers, hooks = {SERVER: agent_mcp.stdio_config(sql_log)}, agent_mcp.hooks(guard)
    else:
        servers = {SERVER: SHOP}
        hooks = {"PreToolUse": [HookMatcher(matcher=f"{FULL('')}.*",       # 🟧 shop のツールだけに関門
                                            hooks=[make_guard(guard == "programmatic")])]}
    return ClaudeAgentOptions(
        model=MODEL,
        system_prompt=coord.prompt,
        max_turns=MAX_TURNS,
        agents={"coordinator": coord, **AGENTS},       # 🟧 agents= に名前 → AgentDefinition を渡す
        extra_args={"agent": "coordinator"},           # 🟧 --agent：メインの Claude 自身を coordinator として動かす
        mcp_servers=servers,
        tools=[DELEGATE],                              # 🟧 標準ツールは Agent だけ残す（Read・Bash などは切る）
        allowed_tools=[DELEGATE] + [FULL(n) for n in ("get_customer", "lookup_order",
                                                       "process_refund", "escalate_to_human")],
        hooks=hooks,
        setting_sources=[],
        strict_mcp_config=True,
        env={"CLAUDE_CONFIG_DIR": EMPTY_HOME,
             "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "1"},   # 🟧 担当を裏で走らせず、終わるまで待つ
    )
