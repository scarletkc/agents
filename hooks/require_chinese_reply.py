#!/usr/bin/env python3
"""Claude Code Stop hook: send an all-English reply back for a Chinese one.

When Claude's last message has Latin letters but no Chinese characters, the
hook blocks the stop and tells Claude to answer again in Chinese. Code blocks,
inline code and URLs are left out of the check, so a reply that is only code
passes.

The hook fails open. Bad input, a missing message, or a turn that a Stop hook
already sent back lets Claude stop as usual, so it never loops.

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
    "你上一条回复里没有任何中文，但用户要求所有回复都用中文。"
    "请用中文把那条回复的内容重新说一遍：代码、命令、路径、报错原文和专有名词保持原样，"
    "不要重复已经执行过的操作。之后的每条回复也都用中文。"
    "如果那段英文是用户明确要的（比如翻译或英文文案），不要重写，用中文补一句说明即可。"
)

FENCED_CODE = re.compile(r"(```|~~~).*?(?:\1|\Z)", re.DOTALL)
INLINE_CODE = re.compile(r"`[^`\n]*`")
URL = re.compile(r"https?://\S+")
HAN = re.compile(r"[㐀-䶿一-鿿豈-﫿]")
LATIN = re.compile(r"[A-Za-z]")


def prose(message: str) -> str:
    """Return the message without code blocks, inline code and URLs."""
    for pattern in (FENCED_CODE, INLINE_CODE, URL):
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
