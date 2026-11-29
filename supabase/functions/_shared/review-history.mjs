export const HISTORY_CATEGORY = "post_correction_history_conflict";
export const HISTORY_OPERATION = "resolve_post_correction_history";

export function historyTargetsOverlap(patch, other) {
  const scopes = (item) => item.operation === HISTORY_OPERATION
    ? (item.members ?? [])
    : [{ target_id: item.target_id ?? item.affected_id, source_block_index: item.source_block_index }];
  if (patch.operation !== HISTORY_OPERATION && other.operation !== HISTORY_OPERATION) return false;
  return scopes(patch).some(a => scopes(other).some(b => a.target_id && a.target_id === b.target_id &&
    (a.source_block_index == null || b.source_block_index == null || a.source_block_index === b.source_block_index)));
}

export function buildHistoryResolution(members, choices, questions, rows) {
  if (!Array.isArray(members) || !members.length || members.length > 12 ||
      !Array.isArray(choices) || choices.length !== members.length) return null;
  const result = [];
  for (const hint of members) {
    const target = hint.target_id;
    const earlier = hint.earlier?.correction_id;
    const later = hint.later?.correction_id;
    const selected = choices.filter(choice => choice?.target_id === target);
    if (typeof target !== "string" || !earlier || !later || earlier === later ||
        selected.length !== 1 || ![earlier, later].includes(selected[0].correction_id)) return null;
    const exact = questions.filter(q => q.question_id === target && q.source_page === hint.source_page &&
      q.source_block_index === hint.source_block_index && q.source_character_offset === hint.source_character_offset);
    if (exact.length !== 1 || exact[0].correction_overlay?.correction_id !== later) return null;
    const original = rows.find(row => row.id === earlier);
    const reintroduced = rows.find(row => row.id === later);
    const valid = (row, category) => row?.proposed_patch?.operation === "replace_item_content" &&
      row.proposed_patch.category === category && row.proposed_patch.target_id === target &&
      row.proposed_patch.source_block_index === hint.source_block_index &&
      Array.isArray(row.proposed_patch.mark_points) && row.proposed_patch.mark_points.length > 0;
    if (!valid(original, "post_correction_source_decision") || !valid(reintroduced, "marking_interpretation_review")) return null;
    const id = selected[0].correction_id;
    const { proposed_patch: patch } = id === earlier ? original : reintroduced;
    result.push({
      target_id: target, source_page: hint.source_page, source_block_index: hint.source_block_index,
      source_character_offset: hint.source_character_offset, earlier_correction_id: earlier, later_correction_id: later,
      selected_correction_id: id, selected_version: { correction_id: id, question_text: patch.question_text ?? null,
        solution_lines: patch.solution_lines ?? [], marking_lines: patch.mark_points.map(point => point.source) },
    });
  }
  return new Set(result.map(row => row.target_id)).size === result.length ? result : null;
}
