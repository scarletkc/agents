from __future__ import annotations

import json
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "hooks/require_chinese_reply.py"


def run_hook(payload: bytes) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        [sys.executable, str(SCRIPT)],
        input=payload,
        capture_output=True,
        timeout=30,
    )


def stop_event(message: str | None, **fields) -> bytes:
    event = {"hook_event_name": "Stop", "stop_hook_active": False, **fields}
    if message is not None:
        event["last_assistant_message"] = message
    return json.dumps(event, ensure_ascii=False).encode("utf-8")


class RequireChineseReplyTest(unittest.TestCase):
    def assert_blocks(self, payload: bytes) -> None:
        result = run_hook(payload)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(result.stdout.isascii())
        decision = json.loads(result.stdout)
        self.assertEqual(decision["decision"], "block")
        self.assertIn("中文", decision["reason"])

    def assert_passes(self, payload: bytes) -> None:
        result = run_hook(payload)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, b"")

    def test_blocks_english_reply(self):
        self.assert_blocks(stop_event("Done. All tests pass and the branch is ready."))

    def test_reason_leaves_files_and_github_text_alone(self):
        result = run_hook(stop_event("All done."))
        reason = json.loads(result.stdout)["reason"]
        self.assertIn("只管对用户说的话", reason)
        self.assertIn("提交信息", reason)

    def test_blocks_english_prose_around_code_with_chinese_comment(self):
        message = "Here is the fix:\n\n```python\nx = 1  # 修复\n```\n\nIt works now."
        self.assert_blocks(stop_event(message))

    def test_passes_chinese_reply(self):
        self.assert_passes(stop_event("已经改好了，测试全部通过。"))

    def test_passes_chinese_reply_with_english_terms(self):
        message = "在 `settings.json` 里加了 Stop hook，见 https://code.claude.com/docs/en/hooks"
        self.assert_passes(stop_event(message))

    def test_passes_code_only_reply(self):
        self.assert_passes(stop_event("```powershell\nGet-ChildItem -Force\n```"))
        self.assert_passes(stop_event("`git status`"))

    def test_passes_chinese_right_after_links(self):
        self.assert_passes(stop_event("[README](https://example.com)里有说明。"))
        self.assert_passes(stop_event("<https://example.com>里有说明。"))
        self.assert_passes(stop_event("https://example.com"))

    def test_passes_nested_fences(self):
        message = "````markdown\n```bash\ngit status\n```\n````"
        self.assert_passes(stop_event(message))
        self.assert_passes(stop_event("~~~\nnot closed by backticks\n```\n~~~"))

    def test_passes_unclosed_fence(self):
        self.assert_passes(stop_event("修好了：\n```python\nprint('hi')"))

    def test_blocks_prose_after_inline_fence_marker(self):
        self.assert_blocks(stop_event("`~~~` starts a code fence."))
        self.assert_blocks(stop_event("```python``` is not a fence opener, so this is prose."))

    def test_passes_double_backtick_code(self):
        self.assert_passes(stop_event("``date``"))
        self.assert_passes(stop_event("``a ` b``"))

    def test_passes_reply_without_letters(self):
        self.assert_passes(stop_event("👍"))

    def test_passes_when_stop_hook_already_sent_turn_back(self):
        self.assert_passes(stop_event("Still English.", stop_hook_active=True))

    def test_passes_missing_or_empty_message(self):
        self.assert_passes(stop_event(None))
        self.assert_passes(stop_event(""))

    def test_fails_open_on_bad_input(self):
        self.assert_passes(b"")
        self.assert_passes(b"not json")
        self.assert_passes(b"[1, 2]")
        self.assert_passes(b"\xff\xfe broken")

    def test_reads_utf8_with_bom(self):
        self.assert_passes(b"\xef\xbb\xbf" + stop_event("好的。"))


if __name__ == "__main__":
    unittest.main()
