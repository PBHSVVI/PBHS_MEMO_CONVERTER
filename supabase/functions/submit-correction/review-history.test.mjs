import assert from "node:assert/strict";
import test from "node:test";
import { buildHistoryResolution, HISTORY_OPERATION, historyTargetsOverlap } from "../_shared/review-history.mjs";

const hint = {
  target_id: "8.1", source_page: 2, source_block_index: 3, source_character_offset: 70,
  earlier: { correction_id: "earlier" }, later: { correction_id: "later" },
};
const choice = { target_id: "8.1", correction_id: "earlier" };
const q = { question_id: "8.1", source_page: 2, source_block_index: 3, source_character_offset: 70,
  correction_overlay: { correction_id: "later" } };
const row = (id, category, text) => ({ id, proposed_patch: {
  operation: "replace_item_content", category, target_id: "8.1", source_block_index: 3,
  solution_lines: [text], mark_points: [{ source: "1A answer" }],
} });
const rows = [
  row("earlier", "post_correction_source_decision", "P = 2T"),
  row("later", "marking_interpretation_review", "y = 2x"),
];

test("the accepted grouped proposal uses only the saved version for the exact occurrence", () => {
  const result = buildHistoryResolution([hint], [{ ...choice, solution_lines: ["tampered"] }], [q], rows);
  assert.deepEqual(result[0].selected_version.solution_lines, ["P = 2T"]);
  assert.equal(buildHistoryResolution([hint], [], [q], rows), null);
  assert.equal(buildHistoryResolution([hint], [choice], [{ ...q, source_page: 4 }], rows), null);
  assert.equal(buildHistoryResolution([hint], [choice], [{ ...q, correction_overlay: { correction_id: "advanced" } }], rows), null);
  assert.equal(buildHistoryResolution([hint], [{ ...choice, correction_id: "another-job-row" }], [q], rows), null);
});

test("staged history protects all its selected occurrences", () => {
  const grouped = { operation: HISTORY_OPERATION, members: [hint, { ...hint, target_id: "8.2" }] };
  const same = { operation: "replace_item_content", target_id: "8.2", source_block_index: 3 };
  assert.equal(historyTargetsOverlap(grouped, same), true);
  assert.equal(historyTargetsOverlap(same, grouped), true);
  assert.equal(historyTargetsOverlap(grouped, { ...same, source_block_index: 6 }), false);
});
