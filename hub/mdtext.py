"""Markdown for chat channels that cannot show all of it.

    plain(text)   WeChat: no markup at all. Headings, lists, quotes and tables become readable plain text.
    feishu(text)  Feishu's post "md" element: has bold, italics, strikethrough, links, lists, quotes, code
                  blocks and rules, but no headings, tables or images. Those are rewritten; the rest is kept.

Fenced code is left as it is (without the fences for WeChat).
"""
from __future__ import annotations

import re
import unicodedata

FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
DELIM = re.compile(r"^ *\|? *:?-+:? *(\| *:?-+:? *)*\|? *$")
HEADING = re.compile(r"^ {0,3}(#{1,6})[ \t]+(.*?)(?:[ \t]+#+)?[ \t]*$")
IMAGE = re.compile(r"!\[([^\]\n]*)\]\(\s*<?([^)\s>]+)>?(?:\s+[\"'][^\"'\n]*[\"'])?\s*\)")
LINK = re.compile(r"\[([^\]\n]+)\]\(\s*<?([^)\s>]+)>?(?:\s+[\"'][^\"'\n]*[\"'])?\s*\)")
TASK = re.compile(r"^(\s*)[-*+][ \t]+\[([ xX])\][ \t]+")


def _cells(row: str) -> list[str]:
    row = row.strip()
    row = row[1:] if row.startswith("|") else row
    row = row[:-1] if row.endswith("|") and not row.endswith("\\|") else row
    out, cur, code = [], "", False
    i = 0
    while i < len(row):
        c = row[i]
        if c == "\\" and row[i + 1:i + 2] == "|":
            cur += "|"
            i += 2
            continue
        if c == "`":
            code = not code
        if c == "|" and not code:
            out.append(cur.strip())
            cur = ""
        else:
            cur += c
        i += 1
    out.append(cur.strip())
    return out


def _width(s: str) -> int:
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in s)


def _blocks(text: str):
    """(kind, lines): kind is "code" (fence lines included), "table" (rows of cells) or "text"."""
    lines = (text or "").replace("\r\n", "\n").split("\n")
    i, buf = 0, []
    while i < len(lines):
        line = lines[i]
        m = FENCE.match(line)
        if m:
            if buf:
                yield "text", buf
                buf = []
            block = [line]
            i += 1
            close = re.compile(r"^ {0,3}" + re.escape(m.group(1)[0]) + "{" + str(len(m.group(1))) + r",}\s*$")
            while i < len(lines):
                block.append(lines[i])
                i += 1
                if close.match(block[-1]):
                    break
            yield "code", block
            continue
        if "|" in line and i + 1 < len(lines) and DELIM.match(lines[i + 1]) and "-" in lines[i + 1]:
            if buf:
                yield "text", buf
                buf = []
            rows = [_cells(line)]
            i += 2
            while i < len(lines) and lines[i].strip() and "|" in lines[i]:
                rows.append(_cells(lines[i]))
                i += 1
            yield "table", rows
            continue
        buf.append(line)
        i += 1
    if buf:
        yield "text", buf


def _inline_plain(s: str) -> str:
    s = IMAGE.sub(lambda m: f"[图片{(' ' + m.group(1)) if m.group(1) else ''}] {m.group(2)}"
                  if m.group(2).startswith(("http://", "https://")) else f"[图片 {m.group(1) or m.group(2)}]", s)
    s = LINK.sub(lambda m: m.group(1) if m.group(1) == m.group(2) or not m.group(2).startswith(("http://", "https://"))
                 else f"{m.group(1)}（{m.group(2)}）", s)
    s = re.sub(r"<(https?://[^>\s]+)>", r"\1", s)
    s = re.sub(r"`([^`\n]+)`", r"\1", s)
    s = re.sub(r"\*\*(?=\S)(.+?)(?<=\S)\*\*", r"\1", s)
    s = re.sub(r"(?<![\w])__(?=\S)(.+?)(?<=\S)__(?!\w)", r"\1", s)
    s = re.sub(r"~~(?=\S)(.+?)(?<=\S)~~", r"\1", s)
    s = re.sub(r"(?<![\w*\\])\*(?=[^\s*])([^*\n]*?[^\s*\\])\*(?![\w*])", r"\1", s)
    s = re.sub(r"(?<![\w*\\])\*([^\s*])\*(?![\w*])", r"\1", s)
    s = re.sub(r"(?<![\w\\])_(?=[^\s_])([^_\n]*?[^\s_\\])_(?!\w)", r"\1", s)
    s = re.sub(r"<br\s*/?>", " ", s, flags=re.I)
    s = re.sub(r"\\([!-/:-@\[-`{-~])", r"\1", s)
    return s


def plain(text: str) -> str:
    """WeChat shows no markdown: drop the markup, keep the words and the shape."""
    out: list[str] = []
    for kind, lines in _blocks(text):
        if kind == "code":
            body = lines[1:-1] if len(lines) > 1 and re.match(r"^ {0,3}(`{3,}|~{3,})\s*$", lines[-1]) else lines[1:]
            out.extend(body)
            continue
        if kind == "table":
            head, rows = lines[0], lines[1:]
            if not rows:
                out.append("｜".join(_inline_plain(c) for c in head))
                continue
            for r in rows:      # one line per row: "header: value" pairs read best on a phone
                pairs = [f"{_inline_plain(h)}：{_inline_plain(v)}" if h else _inline_plain(v)
                         for h, v in zip(head + [""] * (len(r) - len(head)), r) if v]
                out.append("• " + "，".join(pairs))
            continue
        for line in lines:
            m = HEADING.match(line)
            if m:
                t = _inline_plain(m.group(2))
                out.append(f"【{t}】" if len(m.group(1)) <= 2 else f"▍{t}")
                continue
            if re.match(r"^ {0,3}([-*_])(?:[ \t]*\1){2,}[ \t]*$", line):
                out.append("——————")
                continue
            if re.match(r"^ {0,3}(=+|-+)[ \t]*$", line) and out and out[-1].strip():
                out[-1] = f"【{out[-1].strip()}】"            # setext heading underline
                continue
            line = TASK.sub(lambda m: m.group(1) + ("☑ " if m.group(2) != " " else "☐ "), line)
            line = re.sub(r"^(\s*)[-*+][ \t]+", lambda m: m.group(1) + "• ", line)
            q = re.match(r"^ {0,3}((?:> ?)+)", line)
            if q:
                line = "┃ " * q.group(1).count(">") + line[q.end():]
            out.append(_inline_plain(line))
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip()


def feishu(text: str) -> str:
    """Rewrite what Feishu's post markdown does not show; keep what it does."""
    out: list[str] = []
    for kind, lines in _blocks(text):
        if kind == "code":
            out.extend(lines)
            if len(lines) == 1 or not re.match(r"^ {0,3}(`{3,}|~{3,})\s*$", lines[-1]):
                out.append(lines[0].strip()[:3])          # close an unfinished fence
            continue
        if kind == "table":                               # a monospaced, aligned block
            n = max(len(r) for r in lines)
            rows = [[_inline_plain(c) for c in r] + [""] * (n - len(r)) for r in lines]
            w = [max(_width(r[j]) for r in rows) for j in range(n)]
            fmt = lambda r: "  ".join(c + " " * (w[j] - _width(c)) for j, c in enumerate(r)).rstrip()  # noqa: E731
            out.append("```")
            out.append(fmt(rows[0]))
            out.append("  ".join("-" * x for x in w))
            out.extend(fmt(r) for r in rows[1:])
            out.append("```")
            continue
        for line in lines:
            m = HEADING.match(line)
            if m:
                out.append(f"**{m.group(2).strip()}**")
                continue
            if re.match(r"^ {0,3}=+[ \t]*$", line) and out and out[-1].strip():
                out[-1] = f"**{out[-1].strip()}**"           # setext heading underline
                continue
            line = TASK.sub(lambda m: m.group(1) + "- " + ("☑ " if m.group(2) != " " else "☐ "), line)
            line = IMAGE.sub(lambda m: f"[🖼 {m.group(1) or '图片'}]({m.group(2)})"
                             if m.group(2).startswith(("http://", "https://")) else f"🖼 {m.group(1) or m.group(2)}", line)
            line = re.sub(r"<br\s*/?>", " ", line, flags=re.I)
            out.append(line)
    return "\n".join(out)
