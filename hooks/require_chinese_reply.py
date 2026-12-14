#!/usr/bin/env python3
"""Claude Code Stop hook: send an all-English reply back for a Chinese one.

When Claude's last message has Latin letters but no Chinese characters, the
hook blocks the stop and tells Claude to answer again in Chinese. The rule
covers only what Claude says to the user: files, commits, PRs, issues and
comments keep their own language. Code blocks, inline code and URLs are left
out of the check, so a reply that is only code passes.

The hook fails open: on bad input, a missing message, or a turn that a Stop
hook already sent back, it lets Claude stop as usual, so it never loops.

Register it in ~/.claude/settings.json. The `|| exit 0` keeps a missing script
(exit code 2 from Python) from blocking every turn:

    "hooks": {
      "Stop": [
        {
          "hooks": [
            {
              "type": "command",
              "command": "python \"<repo>/hooks/require_chinese_reply.py\" || exit 0",
              "timeout": 10
            }
          ]
        }
      ]
    }
"""

from __future__ import annotations

import json
import re
import sys

REASON = (
    "你上一条回复里没有任何中文，但用户要求你用中文和他们交流。"
    "请用中文把那条回复的内容重新说一遍：代码、命令、路径、报错原文和专有名词保持原样，"
    "不要重复已经执行过的操作。之后对用户的回复也都用中文。"
    "这条要求只管对用户说的话：写进文件、代码、提交信息、PR、issue 和评论的内容，"
    "照原来的语言和仓库惯例写，不要因此改成中文。"
    "如果那段英文是用户明确要的（比如翻译或英文文案），不要重写，用中文补一句说明即可。"
)

FENCE = re.compile(r" {0,3}(`{3,}|~{3,})")
# A span opens and closes with backtick runs of the same length.
INLINE_CODE = re.compile(r"(?<!`)(`+)(?!`).+?(?<!`)\1(?!`)")
# ASCII URL characters without brackets, so a link's closing ")" or ">" and
# the text right after it stay.
URL = re.compile(r"https?://[\w\-.~:/?#@!$&'*+,;=%]+", re.ASCII)
HAN = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
LATIN = re.compile(r"[A-Za-z]")


def strip_fenced_code(message: str) -> str:
    """Drop fenced code blocks, following CommonMark's fence rules.

    A block closes on a line holding only a run of its own fence character at
    least as long as the opening run; without one it runs to the end.
    """
    kept: list[str] = []
    fence = ""
    for line in message.splitlines():
        match = FENCE.match(line)
        if fence:
            run = match.group(1) if match else ""
            closes = run[:1] == fence[:1] and len(run) >= len(fence)
            if closes and not line[match.end():].strip():
                fence = ""
        elif match and not (match.group(1)[0] == "`" and "`" in line[match.end():]):
            fence = match.group(1)
        else:
            kept.append(line)
    return "\n".join(kept)


def prose(message: str) -> str:
    """Return the message without code blocks, inline code and URLs."""
    message = strip_fenced_code(message)
    for pattern in (INLINE_CODE, URL):
        message = pattern.sub(" ", message)
    return message


def needs_chinese(message: str) -> bool:
    text = prose(message)
    return bool(LATIN.search(text)) and not HAN.search(text)


def decide(event: dict) -> dict | None:
    if event.get("stop_hook_active"):
        return None
    message = event.get("last_assistant_message")
    if not isinstance(message, str) or not needs_chinese(message):
        return None
    return {"decision": "block", "reason": REASON}


def main() -> int:
    try:
        # Windows decodes stdin with the console code page, so read bytes.
        event = json.loads(sys.stdin.buffer.read().decode("utf-8-sig"))
        decision = decide(event) if isinstance(event, dict) else None
        if decision:
            # ASCII escapes keep the Chinese reason intact on any code page.
            sys.stdout.write(json.dumps(decision))
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
