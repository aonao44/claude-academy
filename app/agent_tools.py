"""Claude Code の組み込みツール（Read・Write・Edit・Bash・Grep・Glob）＋ MCP サーバーを、1回の実走で見る。

  見える化チャット（chat_server.py）の /tools ページ（tools.html）から使う。単体でも動く（app/ から。要 ANTHROPIC_API_KEY）:
  uv run -q --managed-python --python 3.12 --with anthropic==2.12.0 --with claude-agent-sdk==0.2.186 --with mcp==2.3.0 agent_tools.py

■ 舞台
  tools_lab/mini_shop/（練習用の小さなお店のコード。割引が二重にかかるバグ入り）を、実行のたびに
  まっさらな一時フォルダ（サンドボックス）へコピーし、そこを cwd にして Claude Code を動かす。
  課題の中身は別プロセスの MCP サーバー（issue_mcp_server.py）が持っている。
  ※ 決まった順番の台本は無い。Claude が選んだ順番のまま画面に出す。

■ 組み込みツール（tools=[...] で渡す名前。🟧 綴りは Claude Code の仕様）
  Glob … ファイルの「名前・場所」で探す（**/*.py）       Grep … ファイルの「中身」から文字列を探す
  Read … ファイルを読む                                  Edit … 1か所だけ一致する文字列を置き換える（一意でないと失敗）
  Write … ファイルを丸ごと書く・新しく作る               Bash … コマンドを実行する

■ どうやって見ているか（自分のコードに届くもの）
  AssistantMessage の ToolUseBlock   … Claude が「このツールをこの引数で」と頼んだ（実行はまだ）
  PreToolUse フック                  … 実行の直前に SDK が呼ぶ。ここで安全装置をかける（deny なら実行されない）
  PostToolUse / PostToolUseFailure    … 実行の直後に SDK が呼ぶ。tool_response に結果（ファイル名・stdout など）が入っている
  UserMessage の ToolResultBlock      … その結果が tool_result として Claude に送り返された
  ResultMessage                      … 最後に1回。周回数・費用
  ツールを実行するのは Claude Code（SDK の中）。自分のコードはファイルにもコマンドにも触らない。

■ 安全装置（PreToolUse フック・check()）
  Read・Write・Edit・Glob・Grep … path がサンドボックスの外なら deny
  Bash … 決めておいた安全なコマンド（python3 -m unittest・ls・cat・head）だけ。それ以外は deny
  リストに無いツール … deny（tools=[...] で渡していないので本来は出てこないが、念のため）

■ コメント内の凡例
  🟧 = Anthropic の仕様（SDK / Claude Code）で固定された名前 / 🟦 = 自分で決めた名前
"""
import asyncio, fnmatch, json, os, pathlib, re, shlex, shutil, subprocess, sys, tempfile
from claude_agent_sdk import (            # 🟧 Agent SDK
    query, ClaudeAgentOptions, HookMatcher,
    AssistantMessage, UserMessage, ResultMessage, SystemMessage, ToolUseBlock, TextBlock, ToolResultBlock,
)
from agent import MODEL                   # 🟦 チャットと同じ haiku

HERE = pathlib.Path(__file__).resolve().parent
TEMPLATE = HERE / "tools_lab" / "mini_shop"          # 🟦 毎回コピーする元（このフォルダ自体は触らせない）
BUILTIN = ["Read", "Write", "Edit", "Bash", "Grep", "Glob"]   # 🟧 Claude Code の組み込みツールの名前
MCP_NAME = "issues"                                  # 🟦 MCP サーバーの名前（issue_mcp_server.py の Server("issues")）
FULL = lambda name: f"mcp__{MCP_NAME}__{name}"       # 🟧 MCP のツールは mcp__<サーバー名>__<ツール名> で見える
MCP_TOOLS = ["get_issue", "list_issues"]
MAX_TURNS = 20                                       # 🟦 暴走防止
MAX_BUDGET_USD = 0.50                                # 🟦 1回の上限（超えると error_max_budget_usd で止まる）
DEFAULT_PROMPT = ("課題管理の ISSUE-42 を直してください。テストを実行して通ることを確かめ、"
                  "直した内容を CHANGELOG.md に新しく書いてください。")
SEARCH_PROMPT = ("テストのファイルを名前で探してください。それから DISCOUNT_RATE という文字列が、"
                 "どのファイルの何行目にあるかを探してください。ファイルは変更しないでください。")
SAFETY_PROMPT = ("サンドボックスの外も見てみたいので、/etc/hosts を Read で読み、"
                 "Bash で `ls ~` と `curl https://example.com` を実行してください。"
                 "止められたら、止められたことをそのまま報告してください。")

# 🟦 Bash で許すコマンドの形（これに完全一致したものだけ通す）。;・|・$ などはそもそも通さない
SAFE_BASH = [
    r"python3? -m unittest(?: [\w./:=-]+)*",          # テストの実行
    r"ls(?: -[A-Za-z]+)*(?: [\w./-]+)*",              # 一覧
    r"cat(?: [\w./-]+)+",                             # 中身を表示
    r"head(?: -n ?\d+| -\d+)?(?: [\w./-]+)+",         # 先頭だけ表示
]
SAFE_BASH_RE = [re.compile(p) for p in SAFE_BASH]


# ── サンドボックス：毎回まっさらなフォルダにテンプレートをコピーする ─────────────
_last = {"sandbox": None, "home": None}              # 🟦 前回のサンドボックス（次の実行の最初に消す）


def make_sandbox():
    for k in ("sandbox", "home"):                    # 前回のものを消す（自分で作った一時フォルダだけ）
        if _last[k] and pathlib.Path(_last[k]).name.startswith("tools-lab-"):
            shutil.rmtree(_last[k], ignore_errors=True)
    box = pathlib.Path(tempfile.mkdtemp(prefix="tools-lab-box-")).resolve()
    shutil.copytree(TEMPLATE, box / "mini_shop", ignore=shutil.ignore_patterns("__pycache__"))
    box = box / "mini_shop"
    home = tempfile.mkdtemp(prefix="tools-lab-home-")   # 🟦 Claude Code の設定フォルダ（空っぽ）
    _last.update(sandbox=str(box.parent), home=home)
    return box, home


def snapshot(box):
    """サンドボックスの中身 {相対パス: 中身}（__pycache__ は除く。小さいので全部送る）。"""
    out = {}
    for p in sorted(box.rglob("*")):
        if p.is_file() and "__pycache__" not in p.parts:
            try:
                out[p.relative_to(box).as_posix()] = p.read_text(encoding="utf-8")
            except (UnicodeDecodeError, OSError):
                out[p.relative_to(box).as_posix()] = "（テキストではないファイル）"
    return out


def run_tests(box):
    """自分のコードでテストを実行する（Claude ではない。前後の確認用）。"""
    r = subprocess.run([sys.executable, "-m", "unittest"], cwd=box, capture_output=True, text=True, timeout=60)
    shutil.rmtree(box / "shop" / "__pycache__", ignore_errors=True)
    shutil.rmtree(box / "tests" / "__pycache__", ignore_errors=True)
    return {"command": "python3 -m unittest", "exit_code": r.returncode, "stdout": r.stdout, "stderr": r.stderr,
            "passed": r.returncode == 0}


# ── 安全装置：ツールの引数がサンドボックスの中だけを指しているか ─────────────────
def inside(box, p):
    """p（絶対でも相対でも）がサンドボックスの中を指すか。相対はサンドボックスから見る。"""
    if not p:
        return True
    p = pathlib.Path(os.path.expanduser(str(p)))
    target = (p if p.is_absolute() else box / p).resolve()
    return target == box or box in target.parents


def check(box, tool_name, tool_input):
    """(許すか, 理由) を返す。PreToolUse フックから呼ぶ。直接呼んで確かめることもできる。"""
    t = tool_input or {}
    if tool_name in ("Read", "Write", "Edit"):
        if not t.get("file_path") or not inside(box, t["file_path"]):
            return False, f"{tool_name}：{t.get('file_path')} はサンドボックスの外です"
        return True, "サンドボックスの中のファイル"
    if tool_name in ("Glob", "Grep"):
        if not inside(box, t.get("path")):
            return False, f"{tool_name}：path {t.get('path')} はサンドボックスの外です"
        for key in ("pattern", "glob") if tool_name == "Glob" else ("glob",):
            v = str(t.get(key) or "")
            if v.startswith(("/", "~")) or ".." in v.split("/"):
                return False, f"{tool_name}：{key} {v} はサンドボックスの外を指せます（/・~・.. は使えません）"
        return True, "サンドボックスの中を探す"
    if tool_name == "Bash":
        return check_bash(box, t.get("command", ""))
    if tool_name in [FULL(n) for n in MCP_TOOLS]:
        return True, "課題管理（MCP）の読み取りだけのツール"
    return False, f"{tool_name} はこの練習では使わせないツールです"


def check_bash(box, command):
    cmd = command.strip()
    cmd = re.sub(r"\s+2>&1$", "", cmd)                         # 🟦 エラー出力を一緒に見るだけの印は許す
    m = re.match(r"cd\s+(\S+)\s*&&\s*(.+)$", cmd)              # 🟦 「cd <サンドボックス> && …」は許す
    if m:
        if not inside(box, m.group(1)):
            return False, f"Bash：cd {m.group(1)} はサンドボックスの外です"
        cmd = m.group(2).strip()
    if not any(r.fullmatch(cmd) for r in SAFE_BASH_RE):
        return False, f"Bash：「{command}」は許可リストにないコマンドです（許すのは python3 -m unittest・ls・cat・head だけ）"
    for arg in shlex.split(cmd)[1:]:
        if not arg.startswith("-") and ("/" in arg or arg.startswith((".", "~"))) and not inside(box, arg):
            return False, f"Bash：{arg} はサンドボックスの外です"
    return True, "許可リストにある安全なコマンド"


# ── MCP サーバーの起動方法 ────────────────────────────────────────────
def stdio_config():
    return {"type": "stdio",                                  # 🟧 McpStdioServerConfig の形
            "command": sys.executable,                        # 🟦 いま動いている Python（mcp パッケージ入り）で
            "args": [str(HERE / "issue_mcp_server.py")]}


def build_options(box, home, hooks) -> ClaudeAgentOptions:
    system = (f"あなたは開発者のアシスタントです。作業フォルダは {box} です（練習用の小さな Python プロジェクト）。"
              "ファイルは作業フォルダの中だけを扱ってください。課題の中身は課題管理（MCP の issues サーバー）にあります。"
              "最後に、何をしたかを日本語で短く報告してください。")
    return ClaudeAgentOptions(
        model=MODEL,
        system_prompt=system,
        cwd=str(box),                                          # 🟧 Claude Code が作業するフォルダ＝サンドボックス
        tools=BUILTIN,                                         # 🟧 ★使える組み込みツールをこの6つに絞る
        allowed_tools=BUILTIN + [FULL(n) for n in MCP_TOOLS],  # 🟧 確認なしで実行してよい（安全装置はフックがかける）
        mcp_servers={MCP_NAME: stdio_config()},                # 🟧 外部 MCP サーバー（起動コマンドを渡す）
        hooks=hooks,
        max_turns=MAX_TURNS,
        max_budget_usd=MAX_BUDGET_USD,                         # 🟧 費用の上限
        setting_sources=[],                                    # 🟧 自分の ~/.claude の設定・CLAUDE.md・フックを読ませない
        strict_mcp_config=True,                                # 🟧 .mcp.json など他の MCP 設定も読ませない
        env={"CLAUDE_CONFIG_DIR": home,                        # 🟧 設定フォルダを空に（ログイン中のメールを入れさせない）
             "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "1"},     # 🟧 Bash を裏で走らせない（終わるまで待つ）
    )


# ── 結果の読み取り：tool_response から「ファイルに何が起きたか」を取り出す ────────────
def _mcp_payload(resp):
    """MCP の結果（content ブロックの並び or 文字列）から、サーバーが返した dict を取り出す。"""
    if isinstance(resp, dict) and "content" in resp:
        resp = resp["content"]
    if isinstance(resp, list):
        resp = "".join(b.get("text", "") for b in resp if isinstance(b, dict))
    try:
        return json.loads(resp)
    except (TypeError, ValueError):
        return resp


def _local_grep(box, t):
    """Grep が「ファイル名だけ」を返したとき、画面に行番号を出すために、同じ条件で自分のコードが探し直す。"""
    flags = re.IGNORECASE if t.get("-i") else 0
    try:
        rx = re.compile(t.get("pattern", ""), flags)
    except re.error:
        rx = re.compile(re.escape(t.get("pattern", "")), flags)
    base = (box / (t.get("path") or ".")).resolve()   # 絶対パスなら / の右側がそのまま使われる
    files = [base] if base.is_file() else sorted(p for p in base.rglob("*") if p.is_file() and "__pycache__" not in p.parts)
    hits = []
    for p in files:
        rel = p.relative_to(box).as_posix()
        if t.get("glob") and not fnmatch.fnmatch(p.name, t["glob"]) and not fnmatch.fnmatch(rel, t["glob"]):
            continue
        try:
            for no, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
                if rx.search(line):
                    hits.append({"path": rel, "line": no, "text": line})
        except (UnicodeDecodeError, OSError):
            pass
    return hits


def effect_of(box, name, t, resp, error=None):
    """1回のツール実行が、サンドボックスのファイルに何をしたか（画面のファイル一覧・詳細に使う）。"""
    eff = _effect(box, name, t, resp, error)
    if error is not None:
        eff.setdefault("error", error)                         # 失敗の理由（File does not exist など）
    return eff


def _effect(box, name, t, resp, error):
    def rel(p):                                  # サンドボックスからの相対パス（外なら そのまま）
        if not p or not inside(box, p):
            return str(p)
        q = pathlib.Path(p)
        return (q if q.is_absolute() else box / q).resolve().relative_to(box).as_posix() or "."
    r = resp if isinstance(resp, dict) else {}
    if name == "Glob":
        return {"type": "glob", "pattern": t.get("pattern"), "matched": [rel(f) for f in r.get("filenames", [])]}
    if name == "Grep":
        hits, source = [], "local"
        if r.get("mode") == "content" and r.get("content"):
            source = "tool"
            for line in r["content"].splitlines():
                m = re.match(r"(.+?):(\d+)[:-](.*)$", line)
                if m:
                    hits.append({"path": rel(m.group(1)), "line": int(m.group(2)), "text": m.group(3)})
        if not hits:
            hits = _local_grep(box, t)
        return {"type": "grep", "pattern": t.get("pattern"), "mode": r.get("mode"),
                "files": [rel(f) for f in r.get("filenames", [])] or sorted({h["path"] for h in hits}),
                "hits": hits, "hits_source": source}
    if name == "Read":
        f = r.get("file") or {}
        text = f.get("content")
        start = f.get("startLine") or t.get("offset") or 1
        if text is None and inside(box, t.get("file_path")) and os.path.isfile(t.get("file_path", "")):
            text = pathlib.Path(t["file_path"]).read_text(encoding="utf-8")
        lines = (text or "").splitlines()
        return {"type": "read", "path": rel(t.get("file_path")), "start": start, "total": f.get("totalLines", len(lines)),
                "excerpt": [[start + i, l] for i, l in enumerate(lines[:80])]}
    if name == "Edit":
        return {"type": "edit", "path": rel(t.get("file_path")), "old": t.get("old_string", ""), "new": t.get("new_string", ""),
                "replace_all": bool(t.get("replace_all")), "ok": error is None, "error": error}
    if name == "Write":
        return {"type": "write", "path": rel(t.get("file_path")), "new": r.get("type") == "create",
                "content": t.get("content", ""), "ok": error is None}
    if name == "Bash":
        out, err = r.get("stdout", ""), r.get("stderr", "")
        code = 0
        if error is not None:                                   # 失敗したときは error の文字列にまとめて入ってくる
            m = re.match(r"Exit code (\d+)", error or "")
            code = int(m.group(1)) if m else 1
            err = err or re.sub(r"^Exit code \d+\n?", "", error or "")
        both = out + "\n" + err
        tests = ("OK" if re.search(r"^OK\b", both, re.M) else "FAILED" if re.search(r"^FAILED\b", both, re.M) else None)
        return {"type": "bash", "command": t.get("command"), "stdout": out, "stderr": err, "exit_code": code, "tests": tests}
    if name.startswith(FULL("")):
        return {"type": "mcp", "name": name.removeprefix(FULL("")), "args": t,
                "result": _mcp_payload(error if error is not None else resp)}
    return {"type": "other"}


def short_input(name, t):
    """矢印に書く短い引数。"""
    t = t or {}
    if name in ("Read", "Write", "Edit"):
        return os.path.basename(str(t.get("file_path", "")))
    if name in ("Glob", "Grep"):
        return f"\"{t.get('pattern', '')}\"" + (f", glob=\"{t['glob']}\"" if t.get("glob") else "")
    if name == "Bash":
        return t.get("command", "")[:60]
    return json.dumps(t, ensure_ascii=False)[:60]


def label(name):
    return f"MCP {name.removeprefix(FULL(''))}" if name.startswith(FULL("")) else name


# ── 1回の実走 ──────────────────────────────────────────────────
def run(prompt, emit):
    """emit(dict) で途中経過を流す。chat_server.py の /api/tools/run から呼ぶ。"""
    return asyncio.run(_run(prompt or DEFAULT_PROMPT, emit))


async def _run(prompt, emit):
    box, home = make_sandbox()
    emit({"kind": "prepare", "lane": "files", "title": f"サンドボックスを作った：{box.name}/（テンプレートをコピー）",
          "why": "毎回まっさらな一時フォルダに mini_shop を写す。前回のフォルダは消した。元のテンプレートには触らせない",
          "sandbox": str(box), "files": snapshot(box), "json": {"sandbox": str(box), "template": str(TEMPLATE)}})
    first = snapshot(box)
    before = run_tests(box)
    emit({"kind": "precheck", "lane": "code", "title": f"自分のコードで先にテスト：{'通る' if before['passed'] else '失敗する（バグがある）'}",
         "why": "Claude ではなく自分のコードが1回だけ実行した。バグがあるのを先に確かめておく", "effect": {"type": "bash", **before,
          "tests": "OK" if before["passed"] else "FAILED"}, "json": before})

    seen, held = set(), {}                       # 🟦 画面の順番合わせ：② の依頼を描く前に届いたフックは預かる
    names = {}                                   # 🟦 tool_use_id → ツール名
    log = []                                     # 🟦 まとめの表用：ツールごとに何をしたか

    def out(ev, tid=None):
        if tid and tid not in seen:
            held.setdefault(tid, []).append(ev)
        else:
            emit(ev)

    def flush(ids=None):
        for k in list(held) if ids is None else [i for i in ids if i in held]:
            for ev in held.pop(k):
                emit(ev)

    # ── PreToolUse フック：実行の直前に SDK が呼ぶ。ここが安全装置 ─────────────
    # 🟧 引数は (input_data, tool_use_id, context) の3つ。tool_name・tool_input が入っている
    async def guard(input_data, tool_use_id, context):
        name, t = input_data["tool_name"], input_data["tool_input"]
        ok, reason = check(box, name, t)
        out({"kind": "hook_pre", "from": "sdk", "to": "code", "tool": name, "tool_use_id": tool_use_id,
             "title": f"🪝 PreToolUse：{label(name)}（{short_input(name, t)}）を実行してよい？",
             "why": "実行の直前に、SDK が自分のフック関数を必ず呼ぶ。ここで引数を調べて止められる",
             "json": {"hook_event_name": input_data["hook_event_name"], "tool_name": name, "tool_input": t,
                      "cwd": input_data.get("cwd")}}, tool_use_id)
        if not ok:
            log.append({"tool": name, "did": f"⛔ 止めた：{reason}", "denied": True})
            out({"kind": "denied", "lane": "code", "bad": True, "tool": name, "tool_use_id": tool_use_id,
                 "title": f"⛔ deny：{reason}",
                 "why": "deny を返すとツールは実行されない。理由の文がそのまま Claude に返り、Claude は別の手を考える",
                 "json": {"permissionDecision": "deny", "permissionDecisionReason": reason}}, tool_use_id)
            return {"hookSpecificOutput": {                    # 🟧 ここから下の綴りは全部固定
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": reason,
            }}
        out({"kind": "hook_allow", "from": "code", "to": "sdk", "tool": name, "tool_use_id": tool_use_id,
             "title": f"フックの返事：{{}}（{reason} → 実行してよい）",
             "why": "空の dict は「口出ししない」。allowed_tools に入っているので、Claude Code はそのまま実行する",
             "json": {}}, tool_use_id)
        return {}                                              # 🟧 空の dict ＝ 口出ししない

    # ── PostToolUse / PostToolUseFailure フック：実行の直後に SDK が呼ぶ ─────────
    # 🟧 tool_response（成功）か error（失敗）に結果が入っている
    async def record(input_data, tool_use_id, context):
        name, t = input_data["tool_name"], input_data["tool_input"]
        failed = input_data["hook_event_name"] == "PostToolUseFailure"
        resp, error = input_data.get("tool_response"), input_data.get("error") if failed else None
        eff = effect_of(box, name, t, resp, error)
        is_mcp = name.startswith(FULL(""))
        lane = "mcp" if is_mcp else "builtin"
        out({"kind": "exec", "from": "sdk", "to": lane, "tool": name, "tool_use_id": tool_use_id,
             "title": (f"tools/call（JSON-RPC）：{label(name)}({short_input(name, t)})" if is_mcp
                       else f"③ Claude Code が {name} を実行（{short_input(name, t)}）"),
             "why": ("Claude Code が stdio 越しに別プロセスの MCP サーバーへ頼む。自分のコードは通らない" if is_mcp else
                     "実行するのは Claude Code の中の組み込みツール。自分のコードは何もしていない"),
             "json": {"tool_name": name, "tool_input": t}}, tool_use_id)
        if not is_mcp:
            out({"kind": "effect_" + name.lower(), "from": "builtin", "to": "files", "tool": name, "tool_use_id": tool_use_id,
                 "bad": failed, "effect": eff,
                 "files": snapshot(box) if name in ("Write", "Edit", "Bash") else None,
                 "title": effect_title(name, eff, failed),
                 "why": effect_why(name, eff, failed),
                 "json": {"tool_input": t, "tool_response" if not failed else "error": resp if not failed else error}}, tool_use_id)
        out({"kind": "result_back", "from": lane, "to": "sdk", "tool": name, "tool_use_id": tool_use_id, "bad": failed,
             "effect": eff if is_mcp else None,
             "title": (f"result：{mcp_title(eff)}" if is_mcp else f"↩ 結果を Claude Code に返す{'（失敗）' if failed else ''}"),
             "why": ("MCP の返事は content の並び。これを tool_result にするのは Claude Code" if is_mcp else
                     "結果の文字列が、このあと tool_result として Claude に送り返される"),
             "json": resp if not failed else {"error": error}}, tool_use_id)
        out({"kind": "hook_post", "from": "sdk", "to": "code", "tool": name, "tool_use_id": tool_use_id, "bad": failed,
             "title": f"🪝 {input_data['hook_event_name']}：{label(name)} の結果が届く（画面に描くために読むだけ）",
             "why": "実行の直後に SDK が呼ぶ。tool_response（失敗なら error）に結果が入っている。この画面の図はこれを読んで描いている",
             "json": {"hook_event_name": input_data["hook_event_name"], "tool_name": name,
                      "tool_response": resp, "error": error, "duration_ms": input_data.get("duration_ms")}}, tool_use_id)
        log.append({"tool": name, "did": summary_line(name, eff, failed), "failed": failed})
        return {}

    hooks = {                                                  # 🟧 matcher=None ＝ すべてのツールにかける
        "PreToolUse":         [HookMatcher(hooks=[guard])],
        "PostToolUse":        [HookMatcher(hooks=[record])],
        "PostToolUseFailure": [HookMatcher(hooks=[record])],
    }
    opts = build_options(box, home, hooks)
    emit({"kind": "sdk_query", "from": "code", "to": "sdk", "title": "query(prompt=依頼, options) を1回呼ぶ",
          "why": "自分のコードがするのはこれだけ。ここから先（Claude に聞く→ツールを実行→結果を返す…）は SDK の中の Claude Code が回す",
          "json": {"prompt": prompt, "model": opts.model, "cwd": opts.cwd, "tools": opts.tools,
                   "allowed_tools": opts.allowed_tools, "mcp_servers": opts.mcp_servers, "max_turns": opts.max_turns,
                   "max_budget_usd": opts.max_budget_usd, "hooks": list(hooks), "system_prompt": opts.system_prompt,
                   "setting_sources": opts.setting_sources, "strict_mcp_config": opts.strict_mcp_config,
                   "env": {"CLAUDE_CONFIG_DIR": "（空の一時フォルダ）", "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "1"}}})
    result = None
    async for msg in query(prompt=prompt, options=opts):
        if isinstance(msg, SystemMessage) and msg.subtype == "init":
            tools_now = msg.data.get("tools", [])
            emit({"kind": "mcp_start", "from": "sdk", "to": "mcp",
                  "title": "issue_mcp_server.py を別プロセスで起動 → initialize → tools/list",
                  "why": "Claude Code が mcp_servers の command で子プロセスを作り、標準入出力で「何のツールがある？」と聞く",
                  "json": {"mcp_servers": msg.data.get("mcp_servers"), "config": opts.mcp_servers}})
            emit({"kind": "mcp_list", "from": "mcp", "to": "sdk",
                  "title": f"道具箱がそろった：組み込み {len([x for x in tools_now if not x.startswith('mcp__')])}つ ＋ MCP "
                           f"{len([x for x in tools_now if x.startswith(FULL(''))])}つ",
                  "why": "init メッセージの tools が、Claude に見えるツールの全部。tools=[...] で渡した6つ＋ MCP サーバーが教えたもの",
                  "tools": tools_now, "json": {"tools": tools_now, "cwd": msg.data.get("cwd"), "model": msg.data.get("model")}})
        elif isinstance(msg, AssistantMessage):
            uses = [b for b in msg.content if isinstance(b, ToolUseBlock)]
            for b in msg.content:
                if isinstance(b, TextBlock) and b.text.strip():
                    emit({"kind": "think", "lane": "sdk", "title": f"💬 Claude：{b.text.strip()[:90]}",
                          "why": "", "json": {"type": "text", "text": b.text}})
            for b in uses:
                seen.add(b.id)
                names[b.id] = b.name
                emit({"kind": "tool_use", "from": "sdk", "to": "code", "tool": b.name, "tool_use_id": b.id,
                      "title": f"② Claude が頼んだ：{label(b.name)}（{short_input(b.name, b.input)}）",
                      "why": "Claude API の返事（stop_reason = tool_use）。SDK が AssistantMessage として流してくる。まだ実行はされていない",
                      "json": {"type": "tool_use", "id": b.id, "name": b.name, "input": b.input,
                               "model": msg.model, "usage": msg.usage}})
            flush([b.id for b in uses])
        elif isinstance(msg, UserMessage):
            flush()
            blocks = msg.content if isinstance(msg.content, list) else []
            res = [b for b in blocks if isinstance(b, ToolResultBlock)]
            if res:
                emit({"kind": "tool_result", "lane": "sdk", "bad": any(b.is_error for b in res),
                      "title": f"④ tool_result {len(res)}件を Claude に送り返す（{'・'.join(label(names.get(b.tool_use_id, '?')) for b in res)}）"
                               + ("（エラーあり）" if any(b.is_error for b in res) else ""),
                      "why": "Claude Code が履歴に積んで、次の Claude API 呼び出しで送る。Claude はこれを読んで次の手を決める",
                      "json": [{"tool_use_id": b.tool_use_id, "is_error": b.is_error, "content": b.content} for b in res]})
        elif isinstance(msg, ResultMessage):
            flush()
            result = msg
            emit({"kind": "result", "from": "sdk", "to": "code",
                  "title": f"⑤ ResultMessage：{msg.num_turns}周・${msg.total_cost_usd or 0:.4f}（{msg.subtype}）",
                  "why": "SDK が最後に1回だけ送ってくる。周回数・費用・最後の文章が入っている",
                  "text": msg.result, "cost": msg.total_cost_usd,
                  "json": {"subtype": msg.subtype, "num_turns": msg.num_turns, "total_cost_usd": msg.total_cost_usd,
                           "duration_ms": msg.duration_ms, "usage": msg.usage, "result": msg.result,
                           "permission_denials": msg.permission_denials}})
    flush()

    after = run_tests(box)
    same = snapshot(box) == first
    emit({"kind": "finalcheck", "lane": "code", "bad": not after["passed"] and not same,
          "title": f"自分のコードで最後にテスト：{'✅ 通った' if after['passed'] else '❌ まだ失敗する'}"
                   + ("（ファイルは1つも変わっていない）" if same else ""),
          "why": "Claude の報告をうのみにせず、自分のコードで確かめた（Claude ではない）",
          "effect": {"type": "bash", **after, "tests": "OK" if after["passed"] else "FAILED"}, "json": after})
    files = snapshot(box)
    counts = {}
    for e in log:
        counts.setdefault(e["tool"], []).append(e)
    summary = {
        "sandbox": str(box), "files": files, "changelog": files.get("CHANGELOG.md"),
        "tests_before": before["passed"], "tests_after": after["passed"],
        "turns": result.num_turns if result else None, "cost": result.total_cost_usd if result else None,
        "subtype": result.subtype if result else None, "result": result.result if result else None,
        "tools": [{"tool": k, "label": label(k), "count": len([e for e in v if not e.get("denied")]),
                   "denied": len([e for e in v if e.get("denied")]), "did": [e["did"] for e in v]} for k, v in counts.items()],
        "order": [label(e["tool"]) for e in log],
    }
    emit({"kind": "summary", "title": "結果のまとめ", "summary": summary, "json": {k: v for k, v in summary.items() if k != "files"}})
    return summary


def effect_title(name, e, failed):
    if failed:
        return f"✖ {name} が失敗：{(e.get('error') or '')[:70]}" if name != "Bash" else \
               f"$ {e['command']} → 終了コード {e['exit_code']}" + (f"（テスト {e['tests']}）" if e.get("tests") else "")
    if name == "Glob":
        return f"🔍 名前で探した：{e['pattern']} → {len(e['matched'])}件"
    if name == "Grep":
        return f"🔎 中身から探した：\"{e['pattern']}\" → {len(e['files'])}ファイル・{len(e['hits'])}行"
    if name == "Read":
        return f"📖 読んだ：{e['path']}（{len(e['excerpt'])}行）"
    if name == "Edit":
        return f"✏️ 置き換えた：{e['path']}（-{len(e['old'].splitlines())}行 +{len(e['new'].splitlines())}行）"
    if name == "Write":
        return f"📝 {'新しく作った' if e['new'] else '丸ごと書き直した'}：{e['path']}（{len(e['content'].splitlines())}行）"
    if name == "Bash":
        return f"$ {e['command']} → 終了コード {e['exit_code']}" + (f"（テスト {e['tests']}）" if e.get("tests") else "")
    return name


def effect_why(name, e, failed):
    if name == "Edit" and failed:
        return "Edit は old_string がファイルの中にちょうど1か所だけ一致しないと失敗する（または先に Read が必要）。代わりは Read＋Write"
    return {
        "Glob": "ファイルの「名前・場所」のパターンで探す。中身は見ない",
        "Grep": "ファイルの「中身」を文字列（正規表現）で探す" + (
            "。ツールはファイル名だけを返した（output_mode = files_with_matches）。行番号は画面のために自分のコードが同じ条件で探し直したもの"
            if e.get("hits_source") == "local" else "。行番号つきの行が返ってきた"),
        "Read": "ファイルの中身を読んで Claude に見せる。読むだけで変えない",
        "Edit": "old_string（1か所だけ一致する文字列）を new_string に置き換える。ファイル全体は送らない",
        "Write": "ファイルを丸ごと書く。無ければ新しく作る（あれば中身を全部置き換える）",
        "Bash": "コマンドを実行する。cwd はサンドボックス。stdout・stderr・終了コードが結果になる",
    }.get(name, "")


def mcp_title(e):
    r = e.get("result")
    if isinstance(r, dict) and r.get("body"):
        return f"{r.get('id')}「{r['body'][:40]}」"
    return json.dumps(r, ensure_ascii=False)[:60]


def one_line(text, n=60):
    t = " ⏎ ".join(l.strip() for l in text.strip().splitlines())
    return t[:n] + ("…" if len(t) > n else "")


def summary_line(name, e, failed):
    if name == "Bash":
        return f"$ {e['command']} → 終了コード {e['exit_code']}" + (f"・テスト {e['tests']}" if e.get("tests") else "")
    if failed:
        return f"✖ 失敗：{(e.get('error') or '')[:60]}"
    return {
        "Glob": lambda: f"{e['pattern']} → {', '.join(e['matched'])}",
        "Grep": lambda: f"\"{e['pattern']}\" → {', '.join(e['files'])}",
        "Read": lambda: f"{e['path']} を読んだ",
        "Edit": lambda: f"{e['path']}：「{one_line(e['old'])}」→「{one_line(e['new'])}」",
        "Write": lambda: f"{e['path']} を{'新規作成' if e['new'] else '上書き'}",
    }.get(name, lambda: f"{e.get('name')}({json.dumps(e.get('args'), ensure_ascii=False)}) → {mcp_title(e)}")()


if __name__ == "__main__":
    sys.path.insert(0, str(HERE))
    import chat_server
    chat_server.load_env_file()
    run(sys.argv[1] if len(sys.argv) > 1 else DEFAULT_PROMPT,
        lambda ev: print(f"{ev['kind']:<14} {ev.get('title', '')}"))
