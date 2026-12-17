"""一問一答の md 2本から、単語カードのアプリ（index.html）を作る。

    python3 app/flashcards/build.py      # リポジトリ直下から実行 → app/flashcards/index.html を上書き
    open app/flashcards/index.html       # ブラウザで開く（サーバー不要）

md を書き足したら、もう一度 build.py を実行すれば反映される。
"""

import hashlib
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]       # リポジトリ直下（md は 記録/ にある。このファイルは app/flashcards/）
HERE = Path(__file__).resolve().parent
SOURCES = [("英語", ROOT / "記録" / "英語一問一答.md"), ("内容", ROOT / "記録" / "一問一答.md")]


def md_inline(s: str) -> str:
    """表のセルに出てくる最低限の markdown（**太字**・`コード`）を HTML にする。"""
    s = s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    s = re.sub(r"`([^`]+)`", r"<code>\1</code>", s)
    s = re.sub(r"\*\*([^*]+)\*\*", r"<b>\1</b>", s)
    return s


def mark_meanings(html: str) -> str:
    """（読み：意味）の「：意味」を <span class="mean"> で囲む。画面で隠したり出したりするため。"""
    return re.sub(r"（([^（）：]*)：([^（）]*)）", r'（\1<span class="mean">：\2</span>）', html)


def speak_text(q: str) -> str:
    """読み上げる英語だけを取り出す。かっこの中のカタカナ読み・日本語は外す。"""
    s = re.sub(r"（[^）]*）", " ", q)          # 全角かっこ（読み仮名）を外す
    s = s.replace("／", ", ").replace("⇔", ", ")  # 区切りは読み上げで間を空ける
    s = re.sub(r"【[^】]*】", " ", s)
    s = s.replace("**", "").replace("`", "")
    s = re.sub(r"[^\x20-\x7e]+", " ", s)       # 日本語などを外す
    s = re.sub(r"\s+", " ", s).strip(" /…,.")
    s = re.sub(r"\s+,", ",", s)
    return s if re.search(r"[A-Za-z]{2,}", s) else ""


def speak_sentence(ex: str) -> str:
    """例文の英語を丸ごと読み上げ用にする。太字の印や記号は外す。"""
    s = ex.replace("**", "").replace("`", "")
    s = s.replace("“", '"').replace("”", '"').replace("’", "'").replace("–", " to ")
    s = re.sub(r"\s*[—…]\s*", ", ", s).replace("_", " ")
    s = re.sub(r"[^\x20-\x7e]+", " ", s)
    return re.sub(r"\s+", " ", s).strip(" ,")


def split_row(line: str) -> list[str]:
    # `|` で分ける。ただし `...` の中の | は区切りにしない
    cells, buf, in_code = [], "", False
    for ch in line.strip()[1:-1]:
        if ch == "`":
            in_code = not in_code
        if ch == "|" and not in_code:
            cells.append(buf.strip()); buf = ""
        else:
            buf += ch
    cells.append(buf.strip())
    return cells


def parse(deck: str, path: Path) -> list[dict]:
    cards, h2, h3 = [], "", ""
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("## "):
            h2, h3 = line[3:].strip(), ""
        elif line.startswith("### "):
            h3 = line[4:].strip()
        elif line.startswith("|") and not line.startswith("|---"):
            cells = split_row(line)
            if len(cells) < 2 or cells[0] in ("問", "用語", "単語"):
                continue
            q, a = cells[0], cells[1]
            card = {
                "id": hashlib.sha1(f"{deck}|{q}".encode()).hexdigest()[:12],
                "deck": deck, "group": h2, "sub": h3,
                "q": mark_meanings(md_inline(q)), "a": md_inline(a), "say": speak_text(q),
            }
            if len(cells) >= 4 and cells[2]:   # 例文・訳の列がある行（単語・IT用語）
                m = re.match(r"(.*?)\s*（([^（）]*)）\s*$", cells[2])   # 末尾の（予想 5.10）は出典
                ex, src = (m.group(1), m.group(2)) if m else (cells[2], "")
                card.update(ex=md_inline(ex), ex_src=src, ex_ja=md_inline(cells[3]), say=speak_sentence(ex))
            cards.append(card)
    return cards


def main() -> None:
    cards = [c for deck, p in SOURCES for c in parse(deck, p)]
    html = (HERE / "template.html").read_text(encoding="utf-8")
    html = html.replace("/*__CARDS__*/[]", json.dumps(cards, ensure_ascii=False))
    (HERE / "index.html").write_text(html, encoding="utf-8")
    for deck, _ in SOURCES:
        n_ex = sum(c["deck"] == deck and "ex" in c for c in cards)
        print(f"{deck}: {sum(c['deck'] == deck for c in cards)} 枚（例文つき {n_ex}）")
    print(f"→ {HERE / 'index.html'}")


if __name__ == "__main__":
    main()
