#!/usr/bin/env python3
"""
Regression tests for JS runtime patterns and documentation contracts covering:
  - Issue #3: PCB beginCommandGroup / commitCommandGroup(groupId) / rollbackCommandGroup(groupId)
  - Issue #4: LIB_Device.batchSearchDevices response-shape fallback & exact matching
  - Issue #7: CP2-CP5 evidence-tracked acceptance report template

Executes the REAL JavaScript code blocks extracted from references/api-and-runtime.md
and references/recipes.md using Node.js or macOS built-in JavaScriptCore (`jsc`),
and also runs portable contract assertions when neither JS runtime is present.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

SKILL_ROOT = Path(__file__).resolve().parent.parent
API_DOC = SKILL_ROOT / "references" / "api-and-runtime.md"
RECIPES_DOC = SKILL_ROOT / "references" / "recipes.md"
WORKFLOW_DOC = SKILL_ROOT / "references" / "project-git-and-workflow.md"


def find_js_engine() -> tuple[str, str] | None:
    node = shutil.which("node")
    if node:
        return ("node", node)
    for jsc_path in (
        "/System/Library/Frameworks/JavaScriptCore.framework/Versions/A/Helpers/jsc",
        "/System/Library/Frameworks/JavaScriptCore.framework/Versions/A/Resources/jsc",
    ):
        if Path(jsc_path).is_file():
            return ("jsc", jsc_path)
    return None


def run_js_async(js_body: str) -> dict:
    engine = find_js_engine()
    if engine is None:
        raise unittest.SkipTest("Neither node nor macOS jsc is available in this environment")
    kind, exe = engine
    if kind == "node":
        wrapper = (
            "(async () => {\n"
            + js_body
            + "\n})().then((r) => { console.log(JSON.stringify(r)); }).catch((e) => { console.error(e); process.exit(1); });\n"
        )
    else:
        # JavaScriptCore `jsc` drains microtasks before exit when Promise resolves synchronously/microtask
        wrapper = (
            "let __out = null, __err = null;\n"
            "(async () => {\n"
            + js_body
            + "\n})().then((r) => { __out = JSON.stringify(r); }, (e) => { __err = String(e && e.stack || e); });\n"
            "drainMicrotasks();\n"
            "if (__err !== null) { printErr(__err); quit(1); }\n"
            "print(__out);\n"
        )
    with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as tf:
        tf.write(wrapper)
        tf_path = Path(tf.name)
    try:
        p = subprocess.run([exe, str(tf_path)], capture_output=True, text=True, timeout=15)
        if p.returncode != 0:
            raise AssertionError(f"JS execution failed (rc={p.returncode}):\nSTDOUT:\n{p.stdout}\nSTDERR:\n{p.stderr}")
        return json.loads(p.stdout.strip().splitlines()[-1])
    finally:
        tf_path.unlink(missing_ok=True)


def extract_js_block(md_path: Path, anchor: str) -> str:
    text = md_path.read_text(encoding="utf-8")
    idx = text.find(anchor)
    if idx < 0:
        raise AssertionError(f"Anchor '{anchor}' not found in {md_path}")
    m = re.search(r"[ \t]*```javascript\n(.*?)\n[ \t]*```", text[idx:], re.DOTALL)
    if not m:
        raise AssertionError(f"No javascript code block after '{anchor}' in {md_path}")
    return textwrap.dedent(m.group(1))


class TestRuntimePatterns(unittest.TestCase):
    def test_issue3_pcb_command_group_doc_and_js_execution(self):
        snippet = extract_js_block(API_DOC, "## 5. Native PCB Command Groups")
        # Static contract checks (run on all platforms)
        self.assertIn("commitCommandGroup(groupId)", snippet)
        self.assertIn("rollbackCommandGroup(groupId)", snippet)
        self.assertIn("typeof groupId !== 'string'", snippet)

        # Inject a mock batch body marker replacement and execute all 5 scenarios in a real JS engine!
        driver = """
        async function runScenario(opts) {
          const calls = [];
          let mutationsRan = false;
          const eda = {
            pcb_Document: {
              async beginCommandGroup(name) {
                calls.push(['begin', name]);
                return opts.beginReturn;
              },
              async commitCommandGroup(gid) {
                calls.push(['commit', gid]);
                return opts.commitReturn;
              },
              async rollbackCommandGroup(gid) {
                calls.push(['rollback', gid]);
                if (opts.rollbackThrow) throw new Error(opts.rollbackThrow);
                return opts.rollbackReturn;
              },
            },
          };
          try {
            __SNIPPET__
            return { ok: true, calls, mutationsRan };
          } catch (e) {
            return {
              ok: false,
              message: e.message,
              rollbackWarning: e.rollbackWarning || null,
              calls,
              mutationsRan,
            };
          }
        }
        return {
          happy: await runScenario({ beginReturn: { groupId: 'grp-1' }, commitReturn: true, rollbackReturn: true }),
          missingId: await runScenario({ beginReturn: {}, commitReturn: true, rollbackReturn: true }),
          writeFail: await runScenario({ beginReturn: { groupId: 'grp-2' }, writeThrow: 'WRITE_BOOM', commitReturn: true, rollbackReturn: true }),
          commitFalse: await runScenario({ beginReturn: { groupId: 'grp-3' }, commitReturn: false, rollbackReturn: true }),
          rollbackThrow: await runScenario({ beginReturn: { groupId: 'grp-4' }, writeThrow: 'PRIMARY_ERR', commitReturn: true, rollbackThrow: 'RB_BOOM' }),
          rollbackFalse: await runScenario({ beginReturn: { groupId: 'grp-5' }, writeThrow: 'PRIMARY_ERR_2', commitReturn: true, rollbackReturn: false }),
        };
        """
        injected = snippet.replace(
            "// ... batch PCB edits ...",
            "mutationsRan = true; if (opts.writeThrow) throw new Error(opts.writeThrow);",
        )
        res = run_js_async(driver.replace("__SNIPPET__", injected))

        # 1) Happy path passes exact groupId to commit
        self.assertTrue(res["happy"]["ok"])
        self.assertEqual(res["happy"]["calls"], [["begin", "ai-batch-update"], ["commit", "grp-1"]])

        # 2) Missing groupId aborts BEFORE mutations
        self.assertFalse(res["missingId"]["ok"])
        self.assertFalse(res["missingId"]["mutationsRan"])
        self.assertEqual(res["missingId"]["calls"], [["begin", "ai-batch-update"]])

        # 3) Write throw triggers rollback(groupId) and preserves primary error
        self.assertFalse(res["writeFail"]["ok"])
        self.assertEqual(res["writeFail"]["message"], "WRITE_BOOM")
        self.assertIsNone(res["writeFail"]["rollbackWarning"])
        self.assertEqual(res["writeFail"]["calls"], [["begin", "ai-batch-update"], ["rollback", "grp-2"]])

        # 4) commit returning false throws AND triggers rollback(groupId)
        self.assertFalse(res["commitFalse"]["ok"])
        self.assertIn("commitCommandGroup(grp-3) returned false", res["commitFalse"]["message"])
        self.assertEqual(res["commitFalse"]["calls"], [["begin", "ai-batch-update"], ["commit", "grp-3"], ["rollback", "grp-3"]])

        # 5) rollback throwing/returning false NEVER masks primary error and records rollbackWarning separately
        self.assertEqual(res["rollbackThrow"]["message"], "PRIMARY_ERR")
        self.assertIn("RB_BOOM", res["rollbackThrow"]["rollbackWarning"])
        self.assertEqual(res["rollbackFalse"]["message"], "PRIMARY_ERR_2")
        self.assertIn("returned false", res["rollbackFalse"]["rollbackWarning"])

    def test_issue4_batch_search_fallback_doc_and_js_execution(self):
        snippet = extract_js_block(RECIPES_DOC, "## R2. LCSC Basic-First Batch Part Selection")
        self.assertIn("batchSearchDevices", snippet)
        self.assertIn("getByLcscIds", snippet)
        self.assertIn("queryFailed", snippet)
        self.assertIn("outOfStock", snippet)

        driver = """
        async function runR2(queries, mockApi) {
          const __CLI__ = { args: { queries } };
          const eda = { lib_Device: mockApi };
          const fn = async () => {
            __SNIPPET__
          };
          return await fn();
        }
        // 1) Batch full success with exact match
        const s1 = await runR2(
          [{ wd: 'TLC555CDR', exactLcsc: 'C6986', limit: 10 }],
          {
            async batchSearchDevices() {
              return [{ query: 'TLC555CDR', items: [{ lcscId: 'C6986', mpn: 'TLC555CDR' }, { lcscId: 'C9999', mpn: 'OTHER' }] }];
            },
            async getByLcscIds() { throw new Error('should not fallback'); },
            async search() { throw new Error('should not fallback'); },
          }
        );
        // 2) Batch throws real v4.1.128 shape error -> per-item fallback resolves exact LCSC, marks fuzzy multiple as ambiguous, empty as outOfStock, error as queryFailed
        const s2 = await runR2(
          [
            { wd: 'TLC555CDR', exactLcsc: 'C6986', limit: 10 },
            { wd: '10k 0603', limit: 10 },
            { wd: 'NONEXISTENT_PART', limit: 10 },
            { wd: 'BROKEN_PART', limit: 10 },
          ],
          {
            async batchSearchDevices() {
              throw new Error('unexpected batch-search response shape: "result.lists" is not an array');
            },
            async getByLcscIds(id) { return [{ lcscId: id, mpn: 'TLC555CDR' }]; },
            async search(wd) {
              if (wd === '10k 0603') return [{ lcscId: 'C25804' }, { lcscId: 'C25805' }];
              if (wd === 'NONEXISTENT_PART') return [];
              throw new Error('HTTP 503');
            },
          }
        );
        // 3) Partial batch return: preserves batch hit, falls back ONLY for missing/malformed group
        const fallbackCalls = [];
        const s3 = await runR2(
          [
            { wd: 'R_OK', exactLcsc: 'C25744', limit: 5 },
            { wd: 'C_MISS', exactLcsc: 'C14663', limit: 5 },
          ],
          {
            async batchSearchDevices() {
              return [{ query: 'R_OK', items: [{ lcscId: 'C25744' }] }, { query: 'C_MISS', items: null }];
            },
            async getByLcscIds(id) { fallbackCalls.push(id); return [{ lcscId: id }]; },
            async search() { return []; },
          }
        );
        return { s1, s2, s3, fallbackCalls };
        """
        res = run_js_async(driver.replace("__SNIPPET__", snippet))

        self.assertEqual(res["s1"]["resolved"]["TLC555CDR"]["lcscId"], "C6986")
        self.assertEqual(res["s1"]["queryFailed"], [])

        # s2 distinguishes exact resolved vs ambiguous vs outOfStock vs queryFailed!
        self.assertEqual(res["s2"]["resolved"]["TLC555CDR"]["lcscId"], "C6986")
        self.assertEqual(len(res["s2"]["ambiguous"]["10k 0603"]), 2)
        self.assertEqual([x["query"] for x in res["s2"]["outOfStock"]], ["NONEXISTENT_PART"])
        self.assertEqual([x["query"] for x in res["s2"]["queryFailed"]], ["BROKEN_PART"])

        # s3 preserved batch hit R_OK and fell back ONLY for C_MISS
        self.assertEqual(res["fallbackCalls"], ["C14663"])
        self.assertIn("R_OK", res["s3"]["resolved"])
        self.assertIn("C_MISS", res["s3"]["resolved"])

    def test_issue7_cp2_cp5_evidence_report_template_present(self):
        text = WORKFLOW_DOC.read_text(encoding="utf-8")
        for token in ("Calculated", "Simulated", "Bench-Tested", "Unverified", "N/A", "Risk Acceptance", "4.57 s", "2.12 mm"):
            self.assertIn(token, text, f"Missing Issue #7 evidence template item: {token}")


if __name__ == "__main__":
    unittest.main()
