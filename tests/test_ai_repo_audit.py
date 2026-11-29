from __future__ import annotations

import io
import os
import re
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import ai_repo_audit as audit  # noqa: E402


def _make_git_diff(path: str, hunk_bodies: list[str]) -> str:
    header = (
        f"diff --git a/{path} b/{path}\n"
        "index 1111111..2222222 100644\n"
        f"--- a/{path}\n"
        f"+++ b/{path}\n"
    )
    hunks: list[str] = []
    for idx, body in enumerate(hunk_bodies, start=1):
        start_line = idx * 20
        lines = body.strip("\n").splitlines()
        hunks.append(f"@@ -{start_line},{len(lines)} +{start_line},{len(lines)} @@\n" + "\n".join(lines) + "\n")
    return header + "".join(hunks)


def _extract_code_fences(markdown_text: str) -> list[str]:
    return re.findall(r"```[^\n]*\n(.*?)```", markdown_text, flags=re.DOTALL)


class DiffBoundaryTruncationTests(unittest.TestCase):
    def test_multi_file_diff_drops_whole_files_without_inband_markers(self) -> None:
        diff_a = _make_git_diff("src/alpha.ts", ["+export const alpha = 1;\n+export const alpha2 = 2;"])
        diff_b = _make_git_diff("src/beta.ts", ["+export const beta = 1;\n+export const beta2 = 2;"])
        diff_c = _make_git_diff(
            "src/gamma.ts",
            ["+" + "\n+".join(f"export const g{i} = {i};" for i in range(40))],
        )
        full_diff = "\n\n".join([diff_a.rstrip("\n"), diff_b.rstrip("\n"), diff_c.rstrip("\n")])
        cap = len(diff_a.rstrip("\n")) + 2 + len(diff_b.rstrip("\n")) + 10

        trimmed, truncated_paths, omitted_paths = audit.truncate_diff_for_budget(full_diff, cap)

        self.assertIn("src/alpha.ts", trimmed)
        self.assertIn("src/beta.ts", trimmed)
        self.assertNotIn("src/gamma.ts", trimmed)
        self.assertEqual(truncated_paths, [])
        self.assertEqual(omitted_paths, ["src/gamma.ts"])
        self.assertNotIn("diff truncated", trimmed.lower())
        self.assertNotIn("token budget", trimmed.lower())

    def test_single_oversized_multi_hunk_file_truncates_at_hunk_boundary(self) -> None:
        hunk_1 = "\n".join(f"+const row_{i} = {i};" for i in range(25))
        hunk_2 = "\n".join(f"+const extra_{i} = {i};" for i in range(25))
        oversized = _make_git_diff("src/lib/calendar.ts", [hunk_1, hunk_2]).rstrip("\n")
        cap = len(oversized) - len(hunk_2) // 2

        trimmed, truncated_paths, omitted_paths = audit.truncate_diff_for_budget(oversized, cap)

        self.assertIn("const row_24 = 24;", trimmed)
        self.assertNotIn("const extra_0 = 0;", trimmed)
        self.assertEqual(truncated_paths, ["src/lib/calendar.ts"])
        self.assertEqual(omitted_paths, [])
        self.assertNotIn("diff truncated", trimmed.lower())

    def test_single_oversized_single_hunk_file_truncates_on_clean_newline(self) -> None:
        big_hunk = "\n".join(f"+export const item_{i:03d} = {i};" for i in range(80))
        oversized = _make_git_diff("src/lib/calendar.ts", [big_hunk]).rstrip("\n")
        cap = 600

        trimmed, truncated_paths, omitted_paths = audit.truncate_diff_for_budget(oversized, cap)

        self.assertLessEqual(len(trimmed), cap)
        self.assertEqual(truncated_paths, ["src/lib/calendar.ts"])
        self.assertEqual(omitted_paths, [])
        last_line = trimmed.splitlines()[-1]
        self.assertTrue(last_line.endswith(";"), f"Expected clean line boundary, got: {last_line!r}")
        self.assertNotIn("diff truncated", trimmed.lower())


class ContextCollectionOutOfBandTests(unittest.TestCase):
    def test_incremental_context_keeps_markers_out_of_code_fences(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "src/lib").mkdir(parents=True)
            (root / "src/utils").mkdir(parents=True)
            large_lines = "\n".join(f"export const line_{i:04d} = {i};" for i in range(700))
            (root / "src/lib/calendar.ts").write_text(large_lines + "\n", encoding="utf-8")
            (root / "src/utils/helper.ts").write_text("export const helper = true;\n", encoding="utf-8")

            diff_large = _make_git_diff(
                "src/lib/calendar.ts",
                ["\n".join(f"+export const d_{i:03d} = {i};" for i in range(250))],
            )
            diff_small = _make_git_diff("src/utils/helper.ts", ["+export const helper = true;"])
            diff_text = diff_large.rstrip("\n") + "\n\n" + diff_small.rstrip("\n")

            with mock.patch.object(
                audit.core,
                "run_git",
                return_value="src/lib/calendar.ts\nsrc/utils/helper.ts\n",
            ):
                blob, stats = audit.collect_incremental_context(
                    repo_root=root,
                    base_sha="1111111",
                    head="2222222",
                    changes=[("M", "src/lib/calendar.ts", None), ("M", "src/utils/helper.ts", None)],
                    relevant_paths=["src/lib/calendar.ts", "src/utils/helper.ts"],
                    diff_text=diff_text,
                    commit_log="1111111 update calendar",
                    config={},
                    budget_tokens=1_500,
                )

            fences = _extract_code_fences(blob)
            self.assertTrue(fences, "Expected at least one fenced code block")
            for fence in fences:
                self.assertNotIn("diff truncated", fence.lower())
                self.assertNotIn("file truncated", fence.lower())
                self.assertNotIn("OMITTED DUE TO BUDGET", fence)

            self.assertIn("## OMITTED DUE TO BUDGET", blob)
            outside_fences = re.sub(r"```[^\n]*\n.*?```", "", blob, flags=re.DOTALL)
            self.assertIn("## OMITTED DUE TO BUDGET", outside_fences)
            self.assertTrue(
                "src/lib/calendar.ts" in stats["truncated_files"]
                or "src/utils/helper.ts" in stats["omitted_files"]
            )

    def test_full_chunks_records_truncated_file_and_places_notice_outside_fence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "src").mkdir(parents=True)
            huge_body = "\n".join(f"export const entry_{i:04d} = {i};" for i in range(1500))
            (root / "src/big.ts").write_text(huge_body + "\n", encoding="utf-8")

            with mock.patch.object(audit.core, "run_git", return_value="src/big.ts\n"):
                chunks, truncated_files = audit.collect_full_chunks(root, {}, budget_tokens=2_700)

            self.assertEqual(truncated_files, {"src/big.ts"})
            self.assertEqual(len(chunks), 1)
            fences = _extract_code_fences(chunks[0])
            self.assertEqual(len(fences), 1)
            self.assertNotIn("file truncated", fences[0].lower())
            outside = re.sub(r"```[^\n]*\n.*?```", "", chunks[0], flags=re.DOTALL)
            self.assertIn("## OMITTED DUE TO BUDGET", outside)
            self.assertIn("`src/big.ts`", outside)


class PromptAndPostFilterTests(unittest.TestCase):
    def test_build_audit_prompt_includes_truncation_guardrails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            prompt = audit.build_audit_prompt(
                repo_root=root,
                repo_name="owner/repo",
                config={},
                max_issues=5,
                base_sha="aaaaaaa",
                head="bbbbbbb",
            )
        self.assertIn("OMITTED DUE TO BUDGET", prompt)
        self.assertIn("harness budget", prompt.lower())
        self.assertIn("incomplete", prompt.lower())
        self.assertIn("already runs ci", prompt.lower())

    def test_suppresses_candidate_quoting_harness_truncation_marker(self) -> None:
        candidate = {
            "title": "Syntax error from truncated calendar file",
            "severity": "high",
            "category": "bug",
            "files": ["src/lib/calendar.ts"],
            "problem": (
                "The file ends mid-file with a truncated snippet "
                "('... [diff truncated to stay within incremental token budget]'), "
                "leaving broken TypeScript syntax."
            ),
            "suggested_fix": "Restore the missing lines.",
            "acceptance_criteria": ["File builds cleanly"],
        }
        reason = audit.suppression_reason_for_issue(candidate, truncated_files=set())
        self.assertIsNotNone(reason)

    def test_suppresses_truncated_source_claim_on_truncated_file(self) -> None:
        candidate = {
            "title": "Incomplete function implementation breaks TypeScript build",
            "severity": "high",
            "category": "bug",
            "files": ["./src/lib/calendar.ts:412"],
            "problem": "Function parseEvents ends mid-function with missing closing braces, causing a syntax error.",
            "suggested_fix": "Add the missing closing brace.",
            "acceptance_criteria": ["TypeScript compiles without syntax errors"],
        }
        reason = audit.suppression_reason_for_issue(
            candidate,
            truncated_files={"src/lib/calendar.ts"},
            omitted_files=set(),
        )
        self.assertIsNotNone(reason)
        assert reason is not None
        self.assertIn("src/lib/calendar.ts", reason)

    def test_keeps_real_logic_bug_on_truncated_file(self) -> None:
        candidate = {
            "title": "Null dereference in parseEvents when endDate is omitted",
            "severity": "medium",
            "category": "bug",
            "files": ["src/lib/calendar.ts"],
            "problem": (
                "In parseEvents, event.endDate.toISOString() is called without checking whether "
                "endDate is undefined for all-day events, throwing a TypeError at runtime."
            ),
            "suggested_fix": "Guard with `if (!event.endDate)` before calling `.toISOString()`.",
            "acceptance_criteria": ["All-day events without endDate parse without throwing"],
        }
        reason = audit.suppression_reason_for_issue(
            candidate,
            truncated_files={"src/lib/calendar.ts"},
            omitted_files=set(),
        )
        self.assertIsNone(reason)

    def test_main_suppresses_false_positive_and_files_valid_issue(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "src/lib").mkdir(parents=True)
            (root / "src/lib/calendar.ts").write_text("export const x = 1;\n", encoding="utf-8")

            posted_payloads: list[dict[str, object]] = []

            def fake_gh(method: str, url: str, token: str, payload: dict[str, object] | None = None):
                if method == "GET":
                    return []
                if method == "POST" and url.endswith("/issues"):
                    assert payload is not None
                    posted_payloads.append(payload)
                    return {"number": len(posted_payloads)}
                return {}

            llm_response = {
                "summary": "Found one false positive and one real bug.",
                "issues": [
                    {
                        "title": "File ends mid-file due to truncated snippet",
                        "severity": "high",
                        "category": "bug",
                        "files": ["src/lib/calendar.ts"],
                        "problem": "Ends with '... [diff truncated to stay within incremental token budget]'.",
                        "suggested_fix": "Complete the file.",
                        "acceptance_criteria": ["Compiles"],
                    },
                    {
                        "title": "Missing input validation in query parser",
                        "severity": "medium",
                        "category": "security",
                        "files": ["src/lib/calendar.ts"],
                        "problem": "User-supplied filter string is interpolated without escaping.",
                        "suggested_fix": "Use parameterized query binding.",
                        "acceptance_criteria": ["Special characters are escaped"],
                    },
                ],
            }

            env = {
                "GITHUB_REPOSITORY": "owner/repo",
                "GITHUB_TOKEN": "test-token",
                "GEMINI_API_KEY": "test-gemini-key",
                "AUDIT_FULL": "1",
                "AUDIT_MAX_ISSUES": "1",
            }
            stdout = io.StringIO()
            old_cwd = Path.cwd()
            try:
                os.chdir(root)
                with (
                    mock.patch.dict(os.environ, env, clear=False),
                    mock.patch.object(audit, "current_head", return_value="abcdef1234567"),
                    mock.patch.object(audit, "gh_request", side_effect=fake_gh),
                    mock.patch.object(audit.core, "run_git", return_value="src/lib/calendar.ts\n"),
                    mock.patch.object(audit, "call_provider", return_value=(llm_response, "Gemini `test-model`")),
                    redirect_stdout(stdout),
                ):
                    rc = audit.main()
            finally:
                os.chdir(old_cwd)

            self.assertEqual(rc, 0)
            self.assertEqual(len(posted_payloads), 1)
            self.assertIn("Missing input validation in query parser", str(posted_payloads[0]["title"]))
            self.assertIn("Suppressed false-positive candidate:", stdout.getvalue())


if __name__ == "__main__":
    unittest.main()
