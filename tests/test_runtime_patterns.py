#!/usr/bin/env python3
"""
Regression tests for JS runtime patterns and documentation contracts covering:
  - Issue #3: PCB beginCommandGroup / commitCommandGroup(groupId) / rollbackCommandGroup(groupId)
              incl. strict-mode frozen/primitive errors & truthy non-boolean commit returns
  - Issue #4: LIB_Device.batchSearchDevices real v4.1.128 `group.devices` & `attributes`/`property` shapes,
              bounded fallback, empty `{}` filtering, verified stock===0 vs notFound vs queryFailed
  - Issue #7: CP2-CP5 evidence-tracked acceptance report template & sanitized 555 worked example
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
            "'use strict';\n"
            "(async () => {\n"
            + js_body
            + "\n})().then((r) => { console.log(JSON.stringify(r)); }).catch((e) => { console.error(e); process.exit(1); });\n"
        )
    else:
        wrapper = (
            "'use strict';\n"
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
    def test_issue3_pcb_command_group_strict_mode_and_edge_cases(self):
        snippet = extract_js_block(API_DOC, "## 5. Native PCB Command Groups")
        self.assertIn("commitCommandGroup(groupId)", snippet)
        self.assertIn("rollbackCommandGroup(groupId)", snippet)
        self.assertIn("Object.isExtensible(primaryErr)", snippet)

        driver = """
        async function runScenario(opts) {
          const calls = [];
          const errLogs = [];
          let mutationsRan = false;
          const console = { error: (m) => errLogs.push(String(m)) };
          const eda = {
            pcb_Document: {
              async beginCommandGroup(name) {
                calls.push(['begin', name]);
                if (opts.beginThrow) throw new Error(opts.beginThrow);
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
            return { ok: true, calls, mutationsRan, errLogs };
          } catch (e) {
            return {
              ok: false,
              message: typeof e === 'string' ? e : e.message,
              rollbackWarning: (e && typeof e === 'object') ? (e.rollbackWarning || null) : null,
              calls,
              mutationsRan,
              errLogs,
            };
          }
        }
        return {
          happy: await runScenario({ beginReturn: { groupId: 'grp-1' }, commitReturn: true, rollbackReturn: true }),
          missingId: await runScenario({ beginReturn: { groupId: '   ' }, commitReturn: true, rollbackReturn: true }),
          beginThrows: await runScenario({ beginThrow: 'BEGIN_FAIL', commitReturn: true, rollbackReturn: true }),
          writeFail: await runScenario({ beginReturn: { groupId: 'grp-2' }, writeThrow: 'WRITE_BOOM', commitReturn: true, rollbackReturn: true }),
          commitFalse: await runScenario({ beginReturn: { groupId: 'grp-3' }, commitReturn: false, rollbackReturn: true }),
          // Round-1 [B-5]: truthy non-boolean commit return MUST still trigger rollback!
          commitTruthyStr: await runScenario({ beginReturn: { groupId: 'grp-3b' }, commitReturn: 'yes', rollbackReturn: true }),
          // Round-1 [B-4] & Round-2 [NB-6]: normal extensible Error, frozen Error & primitive string error preserve primaryErr!
          mutableErrRbFail: await runScenario({ beginReturn: { groupId: 'grp-4a' }, writeThrow: 'MUTABLE_PRIMARY', commitReturn: true, rollbackReturn: false }),
          frozenErrRbFail: await runScenario({ beginReturn: { groupId: 'grp-4' }, writeThrowFrozen: 'FROZEN_PRIMARY', commitReturn: true, rollbackReturn: false }),
          stringErrRbThrow: await runScenario({ beginReturn: { groupId: 'grp-5' }, writeThrowPrimitive: 'PRIMITIVE_PRIMARY', commitReturn: true, rollbackThrow: 'RB_BOOM' }),
        };
        """
        injected = snippet.replace(
            "// ... batch PCB edits ...",
            (
                "mutationsRan = true;\n"
                "if (opts.writeThrow) throw new Error(opts.writeThrow);\n"
                "if (opts.writeThrowFrozen) throw Object.freeze(new Error(opts.writeThrowFrozen));\n"
                "if (opts.writeThrowPrimitive) throw opts.writeThrowPrimitive;\n"
            ),
        )
        res = run_js_async(driver.replace("__SNIPPET__", injected))

        self.assertTrue(res["happy"]["ok"])
        self.assertEqual(res["happy"]["calls"], [["begin", "ai-batch-update"], ["commit", "grp-1"]])
        self.assertFalse(res["missingId"]["mutationsRan"])
        self.assertFalse(res["beginThrows"]["mutationsRan"])
        self.assertEqual(res["beginThrows"]["message"], "BEGIN_FAIL")
        self.assertEqual(res["writeFail"]["message"], "WRITE_BOOM")
        self.assertEqual(res["writeFail"]["calls"], [["begin", "ai-batch-update"], ["rollback", "grp-2"]])
        self.assertEqual(res["commitFalse"]["calls"], [["begin", "ai-batch-update"], ["commit", "grp-3"], ["rollback", "grp-3"]])
        self.assertEqual(res["commitTruthyStr"]["calls"], [["begin", "ai-batch-update"], ["commit", "grp-3b"], ["rollback", "grp-3b"]])
        # Normal extensible Error gets rollbackWarning attached AND logged; frozen & primitive errors preserved untouched!
        self.assertEqual(res["mutableErrRbFail"]["message"], "MUTABLE_PRIMARY")
        self.assertIn("returned false", res["mutableErrRbFail"]["rollbackWarning"])
        self.assertEqual(res["frozenErrRbFail"]["message"], "FROZEN_PRIMARY")
        self.assertTrue(any("returned false" in l for l in res["frozenErrRbFail"]["errLogs"]))
        self.assertEqual(res["stringErrRbThrow"]["message"], "PRIMITIVE_PRIMARY")
        self.assertTrue(any("RB_BOOM" in l for l in res["stringErrRbThrow"]["errLogs"]))

    def test_issue4_batch_search_real_v41128_shapes_and_all_failure_modes(self):
        snippet = extract_js_block(RECIPES_DOC, "## R2. LCSC Basic-First Batch Part Selection")
        self.assertIn("g?.devices", snippet)
        self.assertIn("a['Supplier Part']", snippet)
        self.assertIn("notFound", snippet)
        self.assertIn("maxFallback", snippet)

        driver = """
        async function runR2(argsObj, mockApi) {
          const __CLI__ = { args: argsObj };
          const eda = { lib_Device: mockApi };
          return await (async () => {
            __SNIPPET__
          })();
        }

        // 1) Real v4.1.128 batch shape (`group.wd` + `group.devices` + `attributes['Supplier Part']`), strips extra keys!
        let seenApiQueries = null;
        const s1 = await runR2(
          { queries: [
            { wd: 'TLC555CDR', exactLcsc: 'C6986', limit: 10 },
            { wd: 'ZERO_STOCK_PART', exactLcsc: 'C1111', limit: 5 },
          ] },
          {
            async batchSearchDevices(opts) {
              seenApiQueries = opts.queries;
              return [
                { wd: 'TLC555CDR', total: 2, devices: [
                  { uuid: 'u1', displayTitle: 'TLC555CDR', attributes: { 'Supplier Part': 'C6986', 'Manufacturer Part': 'TLC555CDR' }, footprint: { displayTitle: 'SOIC-8' }, jlcLibraryCategory: 'standard', stock: 5000 },
                  { uuid: 'u2', displayTitle: 'OTHER', attributes: { 'Supplier Part': 'C9999' } },
                ] },
                { wd: 'ZERO_STOCK_PART', total: 1, devices: [
                  { uuid: 'u3', displayTitle: 'ZERO', attributes: { 'Supplier Part': 'C1111' }, stock: 0 },
                ] },
              ];
            },
            async getByLcscIds() { throw new Error('should not fallback'); },
            async search() { throw new Error('should not fallback'); },
          }
        );

        // 2) Batch throws real v4.1.128 `"result.lists" is not an array` -> fallback handles real `getByLcscIds` `{property:{supplierId}}`, empty `{}`, fuzzy multi-hit, and HTTP error
        const s2 = await runR2(
          { queries: [
            { wd: 'TLC555CDR', exactLcsc: 'C6986', limit: 10 },
            { wd: 'MISSING_C', exactLcsc: 'C99999999', limit: 5 },
            { wd: '10k 0603', limit: 10 },
            { wd: 'BROKEN_PART', limit: 10 },
          ], maxRetries: 0 },
          {
            async batchSearchDevices() { throw new Error('unexpected batch-search response shape: "result.lists" is not an array'); },
            async getByLcscIds(id, _lib, multi) {
              if (!multi) throw new Error('must pass allowMultiMatch=true');
              if (id === 'C6986') return { uuid: 'u1', name: 'TLC555CDR', jlcLibraryCategory: '', property: { supplierId: 'C6986', manufacturerId: 'TLC555CDR' } };
              return {}; // Real EasyEDA empty-object not-found return!
            },
            async search(wd) {
              if (wd === '10k 0603') return [{ uuid: 'r1', otherProperty: { 'Supplier Part': 'C25804' } }, { uuid: 'r2', otherProperty: { 'Supplier Part': 'C25805' } }];
              throw new Error('HTTP 503');
            },
          }
        );

        // 3) Partial batch + non-array response + maxFallback cap enforcement
        const fallbackCalls = [];
        const s3 = await runR2(
          { queries: [
            { wd: 'R_OK', exactLcsc: 'C25744', limit: 5 },
            { wd: 'C_MISS', exactLcsc: 'C14663', limit: 5 },
            { wd: 'OVER_CAP', exactLcsc: 'C1525', limit: 5 },
          ], maxFallback: 1, maxRetries: 0 },
          {
            async batchSearchDevices() {
              return [
                { wd: 'R_OK', total: 1, devices: [{ uuid: 'ok1', attributes: { 'Supplier Part': 'C25744' } }] },
                { wd: 'C_MISS', total: 0, devices: null },
              ];
            },
            async getByLcscIds(id) { fallbackCalls.push(id); return [{ uuid: 'fb1', property: { supplierId: id } }]; },
            async search() { return []; },
          }
        );

        // 4) Non-array batch response (e.g. `{ lists: null }`) + all-failed fallback -> all in queryFailed, NOT outOfStock/notFound!
        const s4 = await runR2(
          { queries: [{ wd: 'P1', limit: 5 }, { wd: 'P2', limit: 5 }], maxRetries: 0 },
          {
            async batchSearchDevices() { return { lists: null }; },
            async getByLcscIds() { throw new Error('DOWN'); },
            async search() { throw new Error('DOCUMENT_NOT_READY'); },
          }
        );

        return { seenApiQueries, s1, s2, s3, fallbackCalls, s4 };
        """
        res = run_js_async(driver.replace("__SNIPPET__", snippet))

        # Extra fields stripped from API payload
        self.assertEqual(res["seenApiQueries"], [{"wd": "TLC555CDR", "limit": 10}, {"wd": "ZERO_STOCK_PART", "limit": 5}])
        # s1: exact match resolved with verified category+stock; stock===0 routed to outOfStock (NOT resolved!)
        self.assertEqual(res["s1"]["resolved"]["TLC555CDR"]["lcscId"], "C6986")
        self.assertTrue(res["s1"]["resolved"]["TLC555CDR"]["libraryCategoryVerified"])
        self.assertTrue(res["s1"]["resolved"]["TLC555CDR"]["stockVerified"])
        self.assertNotIn("ZERO_STOCK_PART", res["s1"]["resolved"])
        self.assertEqual([x["query"] for x in res["s1"]["outOfStock"]], ["ZERO_STOCK_PART"])

        # s2: real property.supplierId resolved, empty string jlcLibraryCategory -> libraryCategoryVerified=False, empty `{}` goes to notFound
        self.assertEqual(res["s2"]["resolved"]["TLC555CDR"]["lcscId"], "C6986")
        self.assertIsNone(res["s2"]["resolved"]["TLC555CDR"]["libraryCategory"])
        self.assertFalse(res["s2"]["resolved"]["TLC555CDR"]["libraryCategoryVerified"])
        self.assertEqual([x["query"] for x in res["s2"]["notFound"]], ["MISSING_C"])
        self.assertEqual(len(res["s2"]["ambiguous"]["10k 0603"]), 2)
        self.assertEqual([x["query"] for x in res["s2"]["queryFailed"]], ["BROKEN_PART"])

        # s3: preserves R_OK, falls back only for C_MISS, caps OVER_CAP into queryFailed
        self.assertEqual(res["fallbackCalls"], ["C14663"])
        self.assertIn("R_OK", res["s3"]["resolved"])
        self.assertIn("C_MISS", res["s3"]["resolved"])
        self.assertEqual([x["query"] for x in res["s3"]["queryFailed"]], ["OVER_CAP"])

        # s4: non-array batch + all fallback failures -> queryFailed (0 outOfStock, 0 notFound)
        self.assertEqual(len(res["s4"]["queryFailed"]), 2)
        self.assertEqual(res["s4"]["outOfStock"], [])
        self.assertEqual(res["s4"]["notFound"], [])

    def test_issue7_cp2_cp5_evidence_report_template_completeness(self):
        text = WORKFLOW_DOC.read_text(encoding="utf-8")
        for required_token in (
            "Design Rule",
            "Functional Analysis",
            "Physical Bench",
            "Static Check",
            "Calculated",
            "Simulated",
            "Bench-Tested",
            "Unverified",
            "N/A",
            "Risk Acceptance",
            "Schematic Readability",
            "Power Loop",
            "center-to-center",
            "edge-to-edge",
            "Battery Protection",
            "Charge Cutoff",
            "SPICE",
            "4.57 s",
            "2.12 mm",
        ):
            self.assertIn(required_token, text, f"Missing Issue #7 acceptance requirement: {required_token}")


if __name__ == "__main__":
    unittest.main()
