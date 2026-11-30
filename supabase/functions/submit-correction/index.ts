import "jsr:@supabase/functions-js/edge-runtime.d.ts";
import { withSupabase } from "npm:@supabase/server@^1";
import { classifyVisualReviewUnit, ensureVisualEvidenceIds } from "../_shared/visual-evidence.mjs";
import { correctionPredecessorMatchesSource, validateSourceRestoration } from "../_shared/source-restoration.mjs";
import { immutableSourceStateForQuestionOccurrence } from "../_shared/immutable-source-state.mjs";
import { familyNumberingSelection, matchingNumberingMember, numberingConflict, numberingMembers, questionMatchesNumberingSource } from "../_shared/numbering-review.mjs";
import { HISTORY_CATEGORY, HISTORY_OPERATION, buildHistoryResolution } from "../_shared/review-history.mjs";

const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i;
const KINDS = new Set(["suggestion", "typed", "photo", "upload"]);
const QUESTION_ID_RE = /^\d{1,2}(?:\.\d{1,2}){0,2}$/;
const PARSED_CONTENT_QUESTION_ID_RE = /^\d{1,2}(?:\.\d{1,2}){0,3}$/;
const MARK_CODES = new Set(["M", "A", "CA", "F", "S", "R", "S/R", "SF", "AO"]);
const SEMANTIC_RESOLUTION_CODES = new Set(["M", "A", "CA", "F", "S", "R", "S/R", "SF", "AO"]);
const GENERAL_SEMANTIC_TO_CODE: Record<string, string> = {
  method: "M", accuracy: "A", answer: "A", consistent_accuracy: "CA",
  formula: "F", factorisation: "F",
};
const SEMANTIC_LABELS: Record<string, string> = {
  method: "Method", accuracy: "Accuracy", answer: "Answer",
  consistent_accuracy: "Consistent accuracy", formula: "Formula",
  factorisation: "Factorisation", statement: "Statement",
  substitution: "Substitution", reason: "Reason",
  statement_reason: "Statement and reason", answer_only: "Answer only",
};
const ALLOWED_SEMANTICS_BY_CODE: Record<string, Set<string>> = {
  M: new Set(["method"]), A: new Set(["accuracy", "answer"]),
  CA: new Set(["consistent_accuracy"]), F: new Set(["formula", "factorisation"]),
  S: new Set(["statement"]), R: new Set(["reason"]),
  "S/R": new Set(["statement_reason"]), SF: new Set(["substitution"]),
  AO: new Set(["answer_only"]),
};
const DEFAULT_SEMANTIC_BY_CODE: Record<string, string> = {
  M: "method", A: "accuracy", CA: "consistent_accuracy",
  F: "formula", S: "statement", R: "reason", "S/R": "statement_reason",
  SF: "substitution", AO: "answer_only",
};
const GEOMETRY_CONTEXT_RE = /\b(?:euclidean\s+geometry|geometry|theorem|parallel|perpendicular|cyclic|chord|radius|diameter|quadrilateral)\b/i;

function ordinaryMathSemanticProfile(question: Record<string, unknown> | undefined, selected: Record<string, unknown>) {
  const points = Array.isArray(question?.mark_points) ? question.mark_points : [];
  const override = question?.content_override && typeof question.content_override === "object" ? question.content_override as Record<string, unknown> : {};
  const evidence = [question?.source_preview, override.question_text, selected.question_context, selected.context,
    ...points.map((item) => item && typeof item === "object" ? `${(item as Record<string, unknown>).code ?? ""} ${(item as Record<string, unknown>).descriptor ?? ""}` : "")]
    .filter(Boolean).join(" ");
  const geometry = GEOMETRY_CONTEXT_RE.test(evidence);
  const explicitCodes = new Set<string>();
  if (/(?:^|[^A-Z])S\s*(?:\/|-)?\s*R(?=[^A-Z]|$)/i.test(evidence)) explicitCodes.add("S/R");
  for (const code of ["SF", "AO"]) if (new RegExp(`(?:^|[^A-Z])${code}(?=[^A-Z]|$)`, "i").test(evidence)) explicitCodes.add(code);
  const semanticToCode: Record<string, string> = { ...GENERAL_SEMANTIC_TO_CODE };
  if (geometry) Object.assign(semanticToCode, { statement: "S", reason: "R" });
  if (geometry) semanticToCode.statement_reason = "S/R";
  if (explicitCodes.has("SF")) semanticToCode.substitution = "SF";
  if (explicitCodes.has("AO")) semanticToCode.answer_only = "AO";
  const allowedCodes = new Set(["M", "A", "CA", "F", ...(geometry ? ["S", "R", "S/R"] : []), ...explicitCodes]);
  return { name: geometry ? "ordinary_mathematics_geometry" : "ordinary_mathematics_general", geometry, semanticToCode, allowedCodes };
}

function markSemantic(code: string, descriptor: string, profile: ReturnType<typeof ordinaryMathSemanticProfile>): string {
  if (code === "CA") return "consistent_accuracy";
  if (code === "M") return "method";
  if (code === "A") return /\b(?:answer|final)\b/i.test(descriptor) ? "answer" : "accuracy";
  if (code === "F") return "formula";
  if (profile.geometry && code === "S") return "statement";
  if (profile.geometry && code === "R") return "reason";
  if (profile.geometry && code === "S/R") return "statement_reason";
  if (profile.allowedCodes.has("SF") && code === "SF") return "substitution";
  if (profile.allowedCodes.has("AO") && code === "AO") return "answer_only";
  return "other";
}

function uuid(value: unknown): string | null {
  return typeof value === "string" && UUID_RE.test(value) ? value : null;
}
function candidateText(value: unknown): string | null {
  if (!value || typeof value !== "object") return null;
  const obj = value as Record<string, unknown>;
  const v = obj.candidate;
  return typeof v === "string" && v.trim() ? v.trim() : null;
}

async function normalizedSourceLineHash(value: unknown): Promise<string | null> {
  if (typeof value !== "string" || !value.trim()) return null;
  const normalized = value.trim().toLowerCase().replace(/\s+/g, " ");
  const bytes = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(normalized));
  return [...new Uint8Array(bytes)].map((item) => item.toString(16).padStart(2, "0")).join("");
}

function ordinal(value: number): string {
  const mod100 = value % 100;
  if (mod100 >= 11 && mod100 <= 13) return `${value}th`;
  return `${value}${value % 10 === 1 ? "st" : value % 10 === 2 ? "nd" : value % 10 === 3 ? "rd" : "th"}`;
}

async function loadStructure(ctx: any, userId: string, jobId: string): Promise<Record<string, unknown> | null> {
  const path = `${userId}/${jobId}/internal/structure.json`;
  const { data, error } = await ctx.supabaseAdmin.storage.from("memo-files").download(path);
  if (error || !data) return null;
  try {
    const parsed = JSON.parse(await data.text());
    return parsed && typeof parsed === "object" ? parsed as Record<string, unknown> : null;
  } catch {
    return null;
  }
}

async function loadNormalized(ctx: any, userId: string, jobId: string): Promise<Record<string, unknown> | null> {
  const path = `${userId}/${jobId}/internal/normalized.json`;
  const { data, error } = await ctx.supabaseAdmin.storage.from("memo-files").download(path);
  if (error || !data) return null;
  try {
    const parsed = JSON.parse(await data.text());
    return parsed && typeof parsed === "object" ? parsed as Record<string, unknown> : null;
  } catch {
    return null;
  }
}

async function loadVisualEvidence(ctx: any, userId: string, jobId: string): Promise<Record<string, unknown> | null> {
  const path = `${userId}/${jobId}/internal/visual/evidence.json`;
  const { data, error } = await ctx.supabaseAdmin.storage.from("memo-files").download(path);
  if (error || !data) return null;
  try {
    const parsed = JSON.parse(await data.text());
    return parsed && typeof parsed === "object" ? parsed as Record<string, unknown> : null;
  } catch {
    return null;
  }
}

async function visualReviewUnitId(asset: string, page: number, owned: string, status: string): Promise<string> {
  const identity = JSON.stringify({ asset, owned, page, status });
  const bytes = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(identity));
  return [...new Uint8Array(bytes)].map((item) => item.toString(16).padStart(2, "0")).join("").slice(0, 20);
}

function visualMarkChangePage(value: Record<string, unknown>): number | null {
  const direct = Number(value.page ?? value.source_page);
  const match = String(value.rendered_asset_ref ?? "").match(/page-(\d+)/i);
  return Number.isInteger(direct) && direct > 0 ? direct : match ? Number(match[1]) : null;
}

async function visualMarkChangeUnitId(asset: string, page: number | null, affected: string, level: string): Promise<string> {
  const identity = JSON.stringify({ asset, affected, page: Number(page) || 0, level });
  const bytes = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(identity));
  return [...new Uint8Array(bytes)].map((item) => item.toString(16).padStart(2, "0")).join("").slice(0, 20);
}

async function validateVisualMarkChangeUnit(ctx: any, job: any, exception: any, value: Record<string, unknown>) {
  if (exception.category !== "visual_mark_change_review") return { ok: false, error: "visual_mark_change_category_mismatch", status: 400 };
  const decision = String(value.decision ?? "").toUpperCase();
  const asset = String(value.rendered_asset_ref ?? "");
  const page = visualMarkChangePage(value);
  const affected = String(value.affected_question ?? "");
  const level = String(value.level ?? "");
  const sourceBlockIndex = value.source_block_index == null ? null : Number(value.source_block_index);
  const memberIds = Array.isArray(value.member_exception_ids) ? value.member_exception_ids.map(String).sort() : [];
  const evidenceIds = Array.isArray(value.evidence_ids) ? value.evidence_ids.map(String) : [];
  const suppliedCandidates = Array.isArray(value.candidates) ? value.candidates.map((entry: any) => ({ value: Number(entry?.value), observation_count: Number(entry?.observation_count) })).sort((a, b) => a.value - b.value) : [];
  const selectedValue = value.selected_value == null ? null : Number(value.selected_value);
  if (!['USE', 'MANUAL', 'REJECT'].includes(decision) || !asset.startsWith("internal/visual/") || asset.includes("..") || !QUESTION_ID_RE.test(affected) || affected !== String(exception.affected_id ?? "") || !level || !Number.isInteger(sourceBlockIndex) || Number(sourceBlockIndex) < 0 || !memberIds.length || new Set(memberIds).size !== memberIds.length || evidenceIds.length > 200 || new Set(evidenceIds).size !== evidenceIds.length) {
    return { ok: false, error: "invalid_visual_mark_change_unit", status: 400 };
  }
  const { data: rows, error } = await ctx.supabaseAdmin.from("exceptions")
    .select("id,affected_id,category,level,suggestions,status")
    .eq("job_id", job.id).eq("category", "visual_mark_change_review").eq("affected_id", affected)
    .in("status", ["open", "awaiting_reinterpretation", "awaiting_confirmation"]);
  if (error) return { ok: false, error: "visual_mark_change_lookup_failed", status: 502 };
  const matching = (rows ?? []).filter((row: any) => {
    const suggestion = Array.isArray(row.suggestions) ? row.suggestions[0] ?? {} : {};
    return String(suggestion.rendered_asset_ref ?? "") === asset && String(suggestion.level ?? row.level ?? "") === level && visualMarkChangePage(suggestion) === page;
  });
  const actualIds = matching.map((row: any) => String(row.id)).sort();
  const counts = new Map<number, number>();
  for (const row of matching) {
    const suggestion = Array.isArray(row.suggestions) ? row.suggestions[0] ?? {} : {};
    const candidate = Number(suggestion.visual_value);
    if (Number.isInteger(candidate) && candidate >= 0) counts.set(candidate, (counts.get(candidate) ?? 0) + 1);
  }
  const candidates = [...counts.entries()].map(([candidate, count]) => ({ value: candidate, observation_count: count })).sort((a, b) => a.value - b.value);
  const exactMembers = actualIds.length === memberIds.length && actualIds.every((id, index) => id === memberIds[index]);
  const exactCandidates = candidates.length === suppliedCandidates.length && candidates.every((item, index) => item.value === suppliedCandidates[index]?.value && item.observation_count === suppliedCandidates[index]?.observation_count);
  const reviewUnitId = await visualMarkChangeUnitId(asset, page, affected, level);
  if (!matching.length || !exactMembers || !exactCandidates || String(value.review_unit_id ?? "") !== reviewUnitId || (decision === "USE" && !candidates.some((item) => item.value === selectedValue)) || (decision !== "USE" && selectedValue !== null)) {
    return { ok: false, error: "visual_mark_change_unit_changed", status: 409 };
  }
  let availableEvidenceIds: string[] = [];
  const visual = await loadVisualEvidence(ctx, job.user_id, job.id);
  const markChanges = await ensureVisualEvidenceIds(Array.isArray(visual?.mark_changes) ? visual.mark_changes.filter((item) => item && typeof item === "object") as Record<string, unknown>[] : []);
  const linkedEvidenceIds = [...new Set(matching.flatMap((row: any) => {
    const suggestion = Array.isArray(row.suggestions) ? row.suggestions[0] ?? {} : {};
    return suggestion.evidence_id ? [String(suggestion.evidence_id)] : [];
  }))].sort();
  const evidenceRows = linkedEvidenceIds.length
    ? markChanges.filter((item: any) => String(item.rendered_asset_ref ?? "") === asset && linkedEvidenceIds.includes(String(item.evidence_id ?? "")))
    : markChanges.filter((item: any) => String(item.rendered_asset_ref ?? "") === asset && String(item.level ?? "") === level && String(item.question_ref ?? item.owned_question_ref ?? "") === affected && candidates.some((candidate) => candidate.value === Number(item.visual_value)));
  availableEvidenceIds = [...new Set(evidenceRows.map((item: any) => String(item.evidence_id ?? "")).filter(Boolean))].sort();
  const suppliedEvidenceIds = [...evidenceIds].sort();
  if (availableEvidenceIds.length !== suppliedEvidenceIds.length || availableEvidenceIds.some((id, index) => id !== suppliedEvidenceIds[index])) return { ok: false, error: "visual_mark_change_evidence_mismatch", status: 409 };
  return { ok: true, decision, asset, page, affected, level, sourceBlockIndex, memberIds, evidenceIds, candidates, selectedValue, reviewUnitId, rawCount: matching.length, printedValue: value.printed_value == null ? null : Number(value.printed_value) };
}

// BEGIN EFFECTIVE PARENT TOTAL MODEL
function effectiveConfirmedCorrections(rows) {
  const superseded = new Set(rows.map((row) => {
    const patch = row?.proposed_patch && typeof row.proposed_patch === "object"
      ? row.proposed_patch : {};
    return typeof patch.supersedes_correction_id === "string" ? patch.supersedes_correction_id : "";
  }).filter(Boolean));
  return rows.filter((row) => {
    const patch = row?.proposed_patch && typeof row.proposed_patch === "object"
      ? row.proposed_patch : {};
    return !superseded.has(String(row.id ?? "")) && patch.operation !== "withdraw_confirmed_correction";
  });
}

function numericQuestionTotal(question) {
  const stored = question.computed_shorthand_marks == null ? Number.NaN : Number(question.computed_shorthand_marks);
  if (Number.isInteger(stored) && stored >= 0) return stored;
  const points = Array.isArray(question.mark_points) ? question.mark_points : [];
  return points.reduce((total, point) => {
    const count = point && typeof point === "object" ? Number(point.count) : 0;
    return total + (Number.isInteger(count) && count > 0 ? count : 0);
  }, 0);
}

function effectiveVisualItemState(structure, corrections, questionId, sourceBlockIndex) {
  const questions = Array.isArray(structure?.questions) ? structure.questions : [];
  const matches = questions.filter((entry) => entry && typeof entry === "object" &&
    String(entry.question_id ?? "") === questionId && Number(entry.source_block_index) === Number(sourceBlockIndex));
  if (matches.length !== 1) return null;
  const question = matches[0];
  const patches = effectiveConfirmedCorrections(Array.isArray(corrections) ? corrections : []).map((row) => ({
    ...(row.proposed_patch && typeof row.proposed_patch === "object" ? row.proposed_patch : {}),
    _correction_id: row.id,
  }));
  const patch = [...patches].reverse().find((item) => item.operation === "replace_item_content" &&
    String(item.target_id ?? item.affected_id ?? "") === questionId &&
    (item.source_block_index == null || Number(item.source_block_index) === Number(sourceBlockIndex)));
  const total = Number(patch?.expected_total ?? patch?.printed_marks ?? numericQuestionTotal(question));
  if (!Number.isInteger(total) || total < 0 || total > 999) return null;
  return { question, total, correctionId: patch?._correction_id ?? null };
}

function effectiveChildTotal(
  structure,
  corrections,
  parentId,
) {
  const patches = effectiveConfirmedCorrections(corrections).flatMap((row) => {
    const patch = row.proposed_patch ?? {};
    const members = patch.operation === "rename_question_family"
      ? patch.numbering_members.map((member) => ({ ...member, operation: "rename_question_identifier" }))
      : [patch];
    return members.map((member) => ({ ...member, _correction_id: row.id }));
  });
  const questions = Array.isArray(structure.questions) ? structure.questions : [];
  let total = 0;
  for (const rawQuestion of questions) {
    if (!rawQuestion || typeof rawQuestion !== "object") continue;
    const question = rawQuestion;
    const questionId = String(question.question_id ?? "");
    const sourceIndex = Number(question.source_block_index);
    const patch = [...patches].reverse().find((item) => {
      if (item.source_block_index != null && Number(item.source_block_index) !== sourceIndex) return false;
      if (item.numbering_correction_id) {
        return item.source_locator?.source_question_id === String(question.source_question_id ?? questionId) &&
          item.source_locator?.source_page === question.source_page;
      }
      if (item.operation === "rename_question_identifier") {
        return String(item.affected_id ?? item.source_id ?? "") === questionId;
      }
      return item.operation === "replace_item_content" && String(item.target_id ?? item.affected_id ?? "") === questionId;
    });
    let allocation;
    for (const item of [...patches].reverse()) {
      if (item.operation !== "resolve_question_allocation_pairing" || !Array.isArray(item.allocations)) continue;
      const candidate = item.allocations.find((entry) => entry && typeof entry === "object" && String(entry.question_id ?? "") === questionId);
      if (candidate && typeof candidate === "object") { allocation = candidate; break; }
    }
    const projectedId = String(
      patch?.operation === "rename_question_identifier" || patch?.numbering_correction_id
        ? patch.target_id
        : patch?.replacement_id ?? questionId,
    );
    if (!projectedId.startsWith(`${parentId}.`)) continue;
    const verifiedNumbered = patch?.operation === "rename_question_identifier" &&
      String(question.source_heading_major) === String(patch.target_id).split(".")[0]
      ? question.reference_verification?.pending_marks : null;
    const projected = Number(patch?.expected_total ?? patch?.printed_marks ?? allocation?.printed_marks ??
      verifiedNumbered ?? numericQuestionTotal(question));
    if (!Number.isInteger(projected) || projected < 0 || projected > 999) throw new Error("invalid_effective_child_total");
    total += projected;
  }
  for (const patch of patches) {
    if (patch.operation !== "insert_missing_child_question") continue;
    const questionId = String(patch.question_id ?? patch.target_id ?? "");
    if (!questionId.startsWith(`${parentId}.`)) continue;
    const projected = Number(patch.expected_total ?? patch.printed_marks);
    if (!Number.isInteger(projected) || projected < 0 || projected > 999) throw new Error("invalid_effective_child_total");
    total += projected;
  }
  if (!Number.isInteger(total) || total < 0 || total > 999) throw new Error("invalid_effective_child_total");
  return total;
}
// END EFFECTIVE PARENT TOTAL MODEL

function compositeQuestionIds(value: unknown): string[] | null {
  if (typeof value !== "string") return null;
  const ids = value.split(",").map((item) => item.trim());
  if (ids.length < 2 || ids.length > 20 || ids.some((id) => !QUESTION_ID_RE.test(id))) return null;
  return new Set(ids).size === ids.length ? ids : null;
}

type ParsedMarking = {
  points: Array<Record<string, unknown>>;
  total: number;
  mode: "additive" | "conditional_accuracy" | "alternative_max";
  normalizedText: string;
};

function parseMarkingScheme(value: unknown, profile: ReturnType<typeof ordinaryMathSemanticProfile>): ParsedMarking | null {
  if (typeof value !== "string" || !value.trim() || value.length > 4000) return null;
  const fragments = value.replace(/\r/g, "").split(/\n|;|\|/).map((part) => part.trim()).filter(Boolean);
  if (!fragments.length) return null;
  const branches: Array<Array<Record<string, unknown>>> = [[]];
  const normalizedFragments: string[] = [];
  for (const fragment of fragments) {
    if (/^OR$/i.test(fragment)) {
      if (!branches.at(-1)?.length) return null;
      branches.push([]);
      normalizedFragments.push("OR");
      continue;
    }
    const match = fragment.match(/^(\d{1,2})\s*(S\s*(?:\/|-)?\s*R|CA|SF|AO|M|A|F|S|R)\b\s*(.+)$/i);
    if (!match) return null;
    const count = Number(match[1]);
    const rawCode = match[2].toUpperCase().replace(/\s+/g, "");
    const code = ["SR", "S-R"].includes(rawCode) ? "S/R" : rawCode;
    const descriptor = match[3].trim();
    if (!Number.isInteger(count) || count < 1 || count > 10 || !profile.allowedCodes.has(code) || !descriptor || descriptor.length > 500) return null;
    normalizedFragments.push(`${count}${code} ${descriptor}`);
    branches.at(-1)?.push({
      count, code, descriptor,
      semantic: markSemantic(code, descriptor, profile),
      source: `${count}${code} ${descriptor}`,
      notation: "teacher_confirmed",
    });
  }
  if (branches.some((branch) => !branch.length)) return null;
  const branchTotals = branches.map((branch) => {
    const conditional = branch.length >= 2 && branch.every((point) =>
      ["A", "CA"].includes(String(point.code)) && /\bcorrect\b/i.test(String(point.descriptor))
    );
    return {
      total: conditional
        ? Math.max(...branch.map((point) => Number(point.count)))
        : branch.reduce((sum, point) => sum + Number(point.count), 0),
      conditional,
    };
  });
  const points = branches.flat();
  if (points.length > 100) return null;
  const normalizedText = normalizedFragments.join("\n");
  if (branches.length > 1) return { points, total: Math.max(...branchTotals.map((item) => item.total)), mode: "alternative_max", normalizedText };
  return {
    points,
    total: branchTotals[0].total,
    mode: branchTotals[0].conditional ? "conditional_accuracy" : "additive",
    normalizedText,
  };
}

async function dispatchReinterpretation(
  ctx: any,
  correctionId: string,
  jobId: string,
  userId: string,
): Promise<boolean> {
  const token = Deno.env.get("GITHUB_TOKEN");
  const repository =
    Deno.env.get("GITHUB_REPOSITORY") ?? "PBHSVVI/PBHS_MEMO_CONVERTER";
  const ref = Deno.env.get("GITHUB_REF") ?? "main";

  if (!token) {
    await ctx.supabaseAdmin.from("job_events").insert({
      job_id: jobId, user_id: userId,
      event_type: "phase7_correction_reinterpretation_dispatch_failed",
      stage: "phase7_awaiting_reinterpretation",
      payload: { correction_id: correctionId, reason: "server_not_configured" },
    });
    return false;
  }

  const response = await fetch(
    `https://api.github.com/repos/${repository}/actions/workflows/reinterpret-correction.yml/dispatches`,
    {
      method: "POST",
      headers: {
        Authorization: `Bearer ${token}`,
        Accept: "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "Content-Type": "application/json",
        "User-Agent": "PBHS-Memo-Converter-Phase7",
      },
      body: JSON.stringify({ ref, inputs: { correction_id: correctionId } }),
    },
  );

  const eventType = response.ok
    ? "phase7_correction_reinterpretation_dispatched"
    : "phase7_correction_reinterpretation_dispatch_failed";
  await ctx.supabaseAdmin.from("job_events").insert({
    job_id: jobId, user_id: userId, event_type: eventType,
    stage: "phase7_awaiting_reinterpretation",
    payload: {
      correction_id: correctionId, repository, ref,
      ...(response.ok ? {} : { github_http_status: response.status }),
    },
  });
  return response.ok;
}

export default {
  fetch: withSupabase({ auth: "user" }, async (req, ctx) => {
    if (req.method !== "POST") return Response.json({ error: "method_not_allowed" }, { status: 405 });

    let body: Record<string, unknown>;
    try { body = await req.json(); }
    catch { return Response.json({ error: "invalid_json" }, { status: 400 }); }

    const jobId = uuid(body.job_id);
    const exceptionId = uuid(body.exception_id);
    const correctionId = uuid(body.correction_id) ?? crypto.randomUUID();
    const inputKind = typeof body.input_kind === "string" ? body.input_kind : "";
    if (!jobId || !exceptionId || !KINDS.has(inputKind)) {
      return Response.json({ error: "invalid_request" }, { status: 400 });
    }

    const { data: job, error: jobError } = await ctx.supabase
      .from("jobs").select("id,user_id,status,started_at").eq("id", jobId).maybeSingle();
    if (jobError) return Response.json({ error: "job_lookup_failed" }, { status: 502 });
    if (!job) return Response.json({ error: "job_not_found" }, { status: 404 });
    if (!["needs_review", "correction_pending"].includes(job.status)) {
      return Response.json({ error: "job_not_reviewable", status: job.status }, { status: 409 });
    }

    const { data: exception, error: exceptionError } = await ctx.supabase
      .from("exceptions")
      .select("id,job_id,user_id,level,category,affected_id,message,suggestions,status")
      .eq("id", exceptionId).eq("job_id", jobId).maybeSingle();
    if (exceptionError) return Response.json({ error: "exception_lookup_failed" }, { status: 502 });
    if (!exception) return Response.json({ error: "exception_not_found" }, { status: 404 });
    if (exception.status === "resolved" || exception.status === "superseded") {
      return Response.json({ error: "exception_not_active" }, { status: 409 });
    }

    const { data: active } = await ctx.supabase
      .from("corrections").select("id,exception_id")
      .eq("job_id", jobId).eq("confirmation_status", "pending").limit(1);
    if (active?.length) {
      return Response.json({ error: "pending_correction_exists", correction_id: active[0].id, exception_id: active[0].exception_id }, { status: 409 });
    }

    let typedText: string | null = null;
    let storagePath: string | null = null;
    let displayText: string | null = null;
    let proposedPatch: Record<string, unknown> | null = null;
    let exceptionStatus = "awaiting_reinterpretation";

    if (exception.category === HISTORY_CATEGORY) {
      if (inputKind !== "typed" || exception.status !== "open" || !Array.isArray(body.history_resolution)) {
        return Response.json({ error: "review_history_choice_required" }, { status: 400 });
      }
      const members = exception.suggestions?.[0]?.members;
      const structure = await loadStructure(ctx, job.user_id, jobId);
      const { data: rows, error } = await ctx.supabaseAdmin.from("corrections")
        .select("id,proposed_patch").eq("job_id", jobId).eq("confirmation_status", "confirmed");
      if (error || !structure) return Response.json({ error: "review_history_unavailable" }, { status: 502 });
      const selection = buildHistoryResolution(members, body.history_resolution, structure.questions ?? [], rows ?? []);
      if (!selection) return Response.json({ error: "review_history_changed", message: "Resume review to get the current saved versions." }, { status: 409 });
      proposedPatch = { schema_version: "1.0", operation: HISTORY_OPERATION, category: HISTORY_CATEGORY,
        affected_id: exception.affected_id, members: selection, reinterpretation_method: "structured_review_history" };
      typedText = "Choose the intended saved versions for the conflicting reviews.";
      displayText = "Use the selected saved versions for " + selection.map(row => "Question " + row.target_id).join(" and ") + ".";
      exceptionStatus = "awaiting_confirmation";
    } else if (inputKind === "suggestion") {
      const suggestions = Array.isArray(exception.suggestions) ? exception.suggestions : [];
      const index = Number(body.suggestion_index);
      if (!Number.isInteger(index) || index < 0 || index >= suggestions.length) {
        return Response.json({ error: "invalid_suggestion_index" }, { status: 400 });
      }
      const selected = suggestions[index] as Record<string, unknown>;
      const candidate = candidateText(selected);
      displayText = candidate ?? "Suggested interpretation selected.";

      const semanticResolution = body.semantic_resolution;
      if (semanticResolution && typeof semanticResolution === "object") {
        if (exception.category !== "ambiguous_mark_semantics") {
          return Response.json({ error: "semantic_resolution_category_mismatch" }, { status: 400 });
        }
        const value = semanticResolution as Record<string, unknown>;
        const choice = value.choice;
        const candidateId = typeof selected.candidate_id === "string" ? selected.candidate_id : "";
        if (!candidateId || value.candidate_id !== candidateId || !["suggested", "entered", "code"].includes(String(choice))) {
          return Response.json({ error: "invalid_semantic_resolution" }, { status: 400 });
        }
        const questionId = String(exception.affected_id ?? "");
        const match = candidateId.match(/__m(\d+)$/);
        const markIndex = Number(selected.mark_index ?? (match ? Number(match[1]) - 1 : -1));
        if (!QUESTION_ID_RE.test(questionId) || !Number.isInteger(markIndex) || markIndex < 0 || candidateId !== `${questionId.replaceAll(".", "_")}__m${markIndex + 1}`) {
          return Response.json({ error: "invalid_semantic_candidate" }, { status: 400 });
        }
        const structure = await loadStructure(ctx, job.user_id, jobId);
        const questions = Array.isArray(structure?.questions) ? structure.questions : [];
        const question = questions.find((item) => item && typeof item === "object" && String((item as Record<string, unknown>).question_id ?? "") === questionId) as Record<string, unknown> | undefined;
        const points = Array.isArray(question?.mark_points) ? question.mark_points : [];
        const point = points[markIndex] && typeof points[markIndex] === "object" ? points[markIndex] as Record<string, unknown> : null;
        const sourceCount = Number(point?.count);
        const sourceCode = typeof point?.code === "string" ? point.code.toUpperCase() : "";
        const sourceDescriptor = typeof point?.descriptor === "string" ? point.descriptor.trim() : "";
        const profile = ordinaryMathSemanticProfile(question, selected);
        const suggestedSemantic = typeof selected.semantic_type === "string" ? selected.semantic_type : "";
        const suggestedCode = profile.semanticToCode[suggestedSemantic];
        const enteredSemantic = markSemantic(sourceCode, sourceDescriptor, profile);
        if (!point || !Number.isInteger(sourceCount) || sourceCount < 1 || !SEMANTIC_RESOLUTION_CODES.has(sourceCode) || !sourceDescriptor) {
          return Response.json({ error: "semantic_source_unavailable" }, { status: 409 });
        }
        const useSuggestion = choice === "suggested";
        const explicitCode = typeof value.selected_code === "string" ? value.selected_code.toUpperCase() : "";
        const fallbackRequired = !suggestedCode || !profile.allowedCodes.has(sourceCode);
        if ((useSuggestion && !suggestedCode) || (choice === "code" && (!fallbackRequired || !SEMANTIC_RESOLUTION_CODES.has(explicitCode) || !profile.allowedCodes.has(explicitCode)))) {
          return Response.json({ error: "invalid_semantic_choice" }, { status: 400 });
        }
        const selectedCode = String(useSuggestion ? suggestedCode : choice === "code" ? explicitCode : sourceCode);
        const selectedSemantic = String(useSuggestion ? suggestedSemantic : choice === "code" ? DEFAULT_SEMANTIC_BY_CODE[selectedCode] : enteredSemantic);
        if (!ALLOWED_SEMANTICS_BY_CODE[selectedCode]?.has(selectedSemantic)) {
          return Response.json({ error: "invalid_semantic_choice" }, { status: 400 });
        }
        const selectedLabel = SEMANTIC_LABELS[selectedSemantic] ?? selectedSemantic.replaceAll("_", " ");
        const position = markIndex === points.length - 1 ? "final marking point" : `${ordinal(markIndex + 1)} marking point`;
        proposedPatch = {
          schema_version: "1.0",
          operation: "resolve_mark_semantic_conflict",
          category: exception.category,
          affected_id: questionId,
          candidate_id: candidateId,
          mark_index: markIndex,
          source_count: sourceCount,
          source_code: sourceCode,
          source_descriptor: sourceDescriptor,
          selected_code: selectedCode,
          selected_semantic_type: selectedSemantic,
          suggested_semantic_type: suggestedSemantic,
          confidence_score: selected.confidence_score ?? null,
          resolution_method: selected.resolution_method ?? null,
          teacher_choice: choice,
          shorthand_profile: profile.name,
          reinterpretation_method: "structured_semantic_conflict_choice",
        };
        displayText = `Question ${questionId} — ${position}: use ${sourceCount}${selectedCode} — ${sourceDescriptor} (${selectedLabel}).`;
        exceptionStatus = "awaiting_confirmation";
      } else if (
        candidate &&
        exception.category === "unlabeled_mark_bearing_question" &&
        selected.kind === "review_numbering"
      ) {
        proposedPatch = {
          schema_version: "1.0",
          operation: "promote_unlabeled_question",
          category: exception.category,
          affected_id: exception.affected_id,
          target_id: candidate,
          suggestion: selected,
        };
        exceptionStatus = "awaiting_confirmation";
      } else if (
        candidate &&
        [
          "numbering_jump",
          "suspicious_question_identifier",
          "scored_major_precedes_subquestions",
        ].includes(exception.category) &&
        selected.kind === "review_numbering"
      ) {
        proposedPatch = {
          schema_version: "1.0",
          operation: "rename_question_identifier",
          category: exception.category,
          affected_id: exception.affected_id,
          target_id: candidate,
          suggestion: selected,
        };
        exceptionStatus = "awaiting_confirmation";
      }
    } else if (inputKind === "typed") {
      typedText = typeof body.typed_text === "string" ? body.typed_text.trim() : "";
      if (!typedText || typedText.length > 4000) {
        return Response.json({ error: "invalid_typed_text" }, { status: 400 });
      }
      displayText = typedText;
      const allocationResolution = body.allocation_resolution;
      const parentResolution = body.parent_reconciliation;
      const childRepair = body.child_repair;
      const missingChild = body.missing_child;
      const correctionRevision = body.correction_revision;
      const content = body.content_correction;
      const numbering = body.numbering_correction;
      const familyNumbering = body.family_numbering;
      const numberedMarking = body.numbered_marking;
      const visualAssociation = body.visual_association_resolution;
      const visualMarkChange = body.visual_mark_change_resolution;
      if (visualMarkChange && typeof visualMarkChange === "object" && !childRepair) {
        const validated = await validateVisualMarkChangeUnit(ctx, job, exception, visualMarkChange as Record<string, unknown>);
        if (!validated.ok) return Response.json({ error: validated.error }, { status: validated.status });
        let effectiveState: any = null;
        if (validated.decision === "USE") {
          const structure = await loadStructure(ctx, job.user_id, jobId);
          if (!structure) return Response.json({ error: "visual_mark_change_effective_state_unavailable" }, { status: 409 });
          const { data: confirmedRows, error: confirmedError } = await ctx.supabaseAdmin.from("corrections")
            .select("id,proposed_patch").eq("job_id", jobId).eq("confirmation_status", "confirmed");
          if (confirmedError) return Response.json({ error: "visual_mark_change_effective_state_unavailable" }, { status: 502 });
          effectiveState = effectiveVisualItemState(structure, confirmedRows ?? [], validated.affected, validated.sourceBlockIndex);
          if (!effectiveState || effectiveState.total !== validated.selectedValue) {
            return Response.json({ error: "visual_mark_change_effective_total_mismatch", effective_total: effectiveState?.total ?? null }, { status: 409 });
          }
        } else if (validated.decision !== "REJECT") {
          return Response.json({ error: "visual_mark_change_marking_scheme_required" }, { status: 400 });
        }
        proposedPatch = {
          schema_version: "1.0",
          operation: "resolve_visual_mark_change",
          category: exception.category,
          affected_id: validated.affected,
          target_id: validated.affected,
          decision: validated.decision,
          visual_mark_change_decision: validated.decision,
          visual_mark_change_review_unit_id: validated.reviewUnitId,
          visual_mark_change_rendered_asset_ref: validated.asset,
          visual_mark_change_source_page: validated.page,
          visual_mark_change_level: validated.level,
          visual_mark_change_printed_value: validated.printedValue,
          visual_mark_change_selected_value: validated.selectedValue,
          visual_mark_change_matches_effective_total: validated.decision === "USE",
          visual_mark_change_effective_total: effectiveState?.total ?? null,
          visual_mark_change_candidates: validated.candidates,
          visual_mark_change_raw_observation_count: validated.rawCount,
          visual_mark_change_member_exception_ids: validated.memberIds,
          visual_mark_change_evidence_ids: validated.evidenceIds,
          source_block_index: validated.sourceBlockIndex,
          reinterpretation_method: "structured_visual_mark_change_editor",
        };
        displayText = validated.decision === "USE"
          ? `Question ${validated.affected}: confirm the visual ${validated.selectedValue}-mark reading agrees with the current effective item. Preserve the existing content and marking scheme unchanged.`
          : `Question ${validated.affected}: ignore all ${validated.rawCount} conflicting visual mark observations and keep the source-derived state.`;
        exceptionStatus = "awaiting_confirmation";
      } else if (visualAssociation && typeof visualAssociation === "object") {
        if (exception.category !== "visual_evidence_association_uncertain") {
          return Response.json({ error: "visual_association_category_mismatch" }, { status: 400 });
        }
        const value = visualAssociation as Record<string, unknown>;
        const decision = String(value.decision ?? "").toUpperCase();
        const asset = typeof value.rendered_asset_ref === "string" ? value.rendered_asset_ref : "";
        const page = Number(value.source_page);
        const owned = typeof value.original_owned_question_ref === "string" ? value.original_owned_question_ref : "";
        const associationStatus = typeof value.association_status === "string" ? value.association_status : "";
        const targetId = typeof value.target_id === "string" ? value.target_id.trim() : "";
        const suppliedIds = Array.isArray(value.evidence_ids) ? value.evidence_ids.map((item) => String(item)) : [];
        const displayedIds = Array.isArray(value.review_unit_evidence_ids) ? value.review_unit_evidence_ids.map((item) => String(item)) : [];
        const selectionMode = String(value.selection_mode ?? "");
        const suppliedClassification = String(value.unit_classification ?? "");
        const exceptionSuggestions = Array.isArray(exception.suggestions) ? exception.suggestions : [];
        const exceptionMatches = exceptionSuggestions.some((item) => {
          if (!item || typeof item !== "object") return false;
          const suggestion = item as Record<string, unknown>;
          return String(suggestion.rendered_asset_ref ?? "") === asset &&
            Number(suggestion.page) === page &&
            String(suggestion.owned_question_ref ?? exception.affected_id ?? "") === owned;
        });
        if (
          !["ACCEPT", "REASSIGN", "REJECT"].includes(decision) ||
          !asset.startsWith("internal/visual/") || asset.includes("..") ||
          !Number.isInteger(page) || page < 1 || !associationStatus ||
          !suppliedIds.length || suppliedIds.length > 200 ||
          !displayedIds.length || displayedIds.length > 200 ||
          new Set(suppliedIds).size !== suppliedIds.length ||
          new Set(displayedIds).size !== displayedIds.length ||
          !["whole_unit", "explicit_subset"].includes(selectionMode) || !exceptionMatches
        ) {
          return Response.json({ error: "invalid_visual_association_unit" }, { status: 400 });
        }
        const [structure, visual] = await Promise.all([
          loadStructure(ctx, job.user_id, jobId),
          loadVisualEvidence(ctx, job.user_id, jobId),
        ]);
        const questions = Array.isArray(structure?.questions) ? structure.questions.filter((item) => item && typeof item === "object") as Record<string, unknown>[] : [];
        const evidence = await ensureVisualEvidenceIds(Array.isArray(visual?.evidence)
          ? visual.evidence.filter((item) => item && typeof item === "object") as Record<string, unknown>[] : []);
        const markChanges = await ensureVisualEvidenceIds(Array.isArray(visual?.mark_changes)
          ? visual.mark_changes.filter((item) => item && typeof item === "object") as Record<string, unknown>[] : []);
        const raw = [...evidence, ...markChanges].filter((item) => item && typeof item === "object") as Record<string, unknown>[];
        const physical = raw.filter((item) =>
          String(item.rendered_asset_ref ?? "") === asset &&
          Number(item.page) === page &&
          String(item.owned_question_ref ?? "") === owned &&
          (String(item.association_status ?? item.evidence_status ?? "unresolved_question") === associationStatus ||
            associationStatus === "unresolved_question" && suppliedIds.includes(String(item.evidence_id ?? "")))
        );
        const physicalIds = physical.map((item) => String(item.evidence_id ?? "")).filter(Boolean);
        const uniquePhysical = new Set(physicalIds).size === physicalIds.length;
        const exactDisplayed = physicalIds.length === displayedIds.length &&
          uniquePhysical && physicalIds.every((item) => displayedIds.includes(item));
        const selected = physical.filter((item) => suppliedIds.includes(String(item.evidence_id ?? "")));
        const exactSelected = selected.length === suppliedIds.length;
        const classification = classifyVisualReviewUnit(physical);
        const completeSelection = suppliedIds.length === physicalIds.length &&
          physicalIds.every((item) => suppliedIds.includes(item));
        const selectionAllowed = decision === "REJECT"
          ? completeSelection && selectionMode === "whole_unit"
          : classification === "normal"
          ? completeSelection && selectionMode === "whole_unit"
          : selectionMode === "explicit_subset";
        if (!physical.length || !exactDisplayed || !exactSelected || suppliedClassification !== classification || !selectionAllowed) {
          return Response.json({ error: "visual_association_evidence_mismatch" }, { status: 409 });
        }
        const currentTarget = questions.filter((item) => String(item.question_id ?? "") === targetId);
        const ownerCandidates = questions.filter((item) => String(item.question_id ?? "") === owned || String(item.source_question_id ?? "") === owned);
        const pageOwners = ownerCandidates.filter((item) => Number(item.source_page ?? (item.source_ref as Record<string, unknown> | undefined)?.page) === page);
        const sourceOwner = pageOwners.length ? pageOwners : ownerCandidates;
        if (
          (decision === "REJECT" && targetId) ||
          (decision !== "REJECT" && (!QUESTION_ID_RE.test(targetId) || currentTarget.length !== 1)) ||
          (decision === "ACCEPT" && (sourceOwner.length !== 1 || String(sourceOwner[0].question_id ?? "") !== targetId))
        ) {
          return Response.json({ error: "invalid_visual_association_target" }, { status: 400 });
        }
        const reviewUnitId = await visualReviewUnitId(asset, page, owned, associationStatus);
        if (String(value.review_unit_id ?? "") !== reviewUnitId) {
          return Response.json({ error: "visual_association_unit_changed" }, { status: 409 });
        }
        const claimedQuestionRefs = [...new Set(selected.map((item) => String(item.question_ref ?? "")).filter(Boolean))];
        const sourcePageBboxes = selected.map((item) => item.source_page_bbox ?? item.bbox).filter((bbox, index, all) =>
          Array.isArray(bbox) && bbox.length === 4 && all.findIndex((candidate) => JSON.stringify(candidate) === JSON.stringify(bbox)) === index
        );
        const ownedBbox = selected.find((item) => Array.isArray(item.owned_bbox) && item.owned_bbox.length === 4)?.owned_bbox ?? null;
        proposedPatch = {
          schema_version: "1.0",
          operation: "resolve_visual_evidence_association",
          category: exception.category,
          affected_id: exception.affected_id,
          decision,
          review_unit_id: reviewUnitId,
          evidence_ids: suppliedIds,
          review_unit_evidence_ids: physicalIds,
          selection_mode: selectionMode,
          unit_classification: classification,
          rendered_asset_ref: asset,
          source_page: page,
          source_page_bboxes: sourcePageBboxes,
          owned_bbox: ownedBbox,
          original_claimed_question_refs: claimedQuestionRefs,
          original_owned_question_ref: owned || null,
          association_status: associationStatus,
          target_id: decision === "REJECT" ? null : targetId,
          reinterpretation_method: "structured_visual_association_editor",
        };
        displayText = decision === "REJECT"
          ? `Reject all ${physicalIds.length} visual observations from the page ${page} source region as unusable memo evidence.`
          : decision === "ACCEPT"
          ? `Accept ${suppliedIds.length} selected visual observation${suppliedIds.length === 1 ? "" : "s"} from page ${page} for Question ${targetId}.`
          : `Reassign ${suppliedIds.length} selected visual observation${suppliedIds.length === 1 ? "" : "s"} from page ${page} to Question ${targetId}.`;
        exceptionStatus = "awaiting_confirmation";
      } else if (correctionRevision && typeof correctionRevision === "object") {
        if (!String(exception.category ?? "").startsWith("correction_")) {
          return Response.json({ error: "correction_revision_category_mismatch" }, { status: 400 });
        }
        const value = correctionRevision as Record<string, unknown>;
        const priorId = typeof value.supersedes_correction_id === "string" ? value.supersedes_correction_id.trim() : "";
        const action = String(value.action ?? "");
        const { data: prior } = await ctx.supabase.from("corrections")
          .select("id,job_id,user_id,proposed_patch,confirmation_status,applied_at")
          .eq("id", priorId).eq("job_id", jobId).maybeSingle();
        const oldPatch = prior?.proposed_patch && typeof prior.proposed_patch === "object" ? prior.proposed_patch as Record<string, unknown> : null;
        if (!UUID_RE.test(priorId) || !prior || prior.confirmation_status !== "confirmed" || prior.applied_at || oldPatch?.operation !== "insert_missing_child_question") {
          return Response.json({ error: "prior_correction_not_revisable" }, { status: 400 });
        }
        if (action === "withdraw") {
          proposedPatch = { schema_version: "1.0", operation: "withdraw_confirmed_correction", category: exception.category, affected_id: exception.affected_id, target_id: oldPatch.target_id, supersedes_correction_id: priorId, supersession_reason: "teacher_withdrew_previous_change", reinterpretation_method: "structured_correction_withdrawal" };
          displayText = `Withdraw the previous request to add Question ${String(oldPatch.question_id ?? oldPatch.target_id ?? "")}. The original decision remains in the audit history.`;
          exceptionStatus = "awaiting_confirmation";
        } else if (action === "amend") {
          const parentId = String(oldPatch.parent_id ?? oldPatch.affected_id ?? "");
          const questionId = typeof value.question_id === "string" ? value.question_id.trim() : "";
          const markingText = typeof value.marking_text === "string" ? value.marking_text.trim() : "";
          const printedMarks = Number(value.printed_marks);
          const structure = await loadStructure(ctx, job.user_id, jobId);
          const questions = Array.isArray(structure?.questions) ? structure.questions : [];
          const duplicate = questions.some((entry) => entry && typeof entry === "object" && String((entry as Record<string, unknown>).question_id ?? "") === questionId);
          const parsed = parseMarkingScheme(markingText, ordinaryMathSemanticProfile(undefined, {}));
          if (!QUESTION_ID_RE.test(parentId) || !QUESTION_ID_RE.test(questionId) || !questionId.startsWith(`${parentId}.`) || questionId === parentId || duplicate || !Number.isInteger(printedMarks) || printedMarks < 1 || printedMarks > 999 || !parsed || parsed.total !== printedMarks) {
            return Response.json({ error: duplicate ? "missing_child_identifier_conflict" : "invalid_correction_amendment" }, { status: 400 });
          }
          proposedPatch = { schema_version: "1.0", operation: "insert_missing_child_question", category: "question_total_mismatch", affected_id: parentId, parent_id: parentId, target_id: questionId, question_id: questionId, printed_marks: printedMarks, mark_points: parsed.points, expected_total: parsed.total, mark_calculation_mode: parsed.mode, supersedes_correction_id: priorId, supersession_reason: "teacher_amended_previous_change", reconciliation_scope: "missing_child", reinterpretation_method: "structured_correction_amendment" };
          displayText = `Replace the previous request with: add Question ${questionId} to Question ${parentId} using the supplied ${parsed.total}-mark scheme. The earlier request remains in the audit history.`;
          exceptionStatus = "awaiting_confirmation";
        } else return Response.json({ error: "invalid_correction_revision_action" }, { status: 400 });
      } else if (familyNumbering && typeof familyNumbering === "object") {
        const structure = await loadStructure(ctx, job.user_id, jobId);
        const { data: confirmed, error: correctionsError } = await ctx.supabaseAdmin.from("corrections")
          .select("id,proposed_patch").eq("job_id", jobId).eq("confirmation_status", "confirmed");
        if (correctionsError) return Response.json({ error: "prior_correction_lookup_failed" }, { status: 502 });
        const { data: active, error: activeError } = await ctx.supabaseAdmin.from("exceptions")
          .select("id,category,affected_id,suggestions").eq("job_id", jobId)
          .eq("category", "question_parent_heading_mismatch").eq("status", "open");
        if (activeError) return Response.json({ error: "numbering_review_lookup_failed" }, { status: 502 });
        const selection = familyNumberingSelection(exception, active ?? [], structure?.questions ?? [],
          (familyNumbering as Record<string, unknown>).members, confirmed ?? []);
        const selected = selection.selections;
        if (!selected) return Response.json({ error: selection.error, question_id: selection.question_id }, { status: 400 });
        const members = await Promise.all(selected.map(async ({ exceptionId, source, target, question }) => ({
          exception_id: exceptionId, affected_id: source.printed, target_id: target, source_block_index: source.block,
          source_locator: {
            schema_version: "1.0", source_question_id: source.printed, source_page: source.page,
            parent_heading: source.heading, source_character_offset: source.offset, original_source_block_index: source.block,
            source_line_hash: /^[0-9a-f]{64}$/.test(String(question.source_line_hash ?? ""))
              ? question.source_line_hash : await normalizedSourceLineHash(question.source_line),
          },
        })));
        if (members.some(member => !member.source_locator.source_line_hash)) {
          return Response.json({ error: "invalid_numbering_source_locator" }, { status: 400 });
        }
        proposedPatch = {
          schema_version: "1.0", operation: "rename_question_family", category: exception.category,
          affected_id: exception.affected_id, numbering_members: members,
          correction_scope: "numbering_only", reinterpretation_method: "structured_family_numbering",
        };
        const replaced = new Set((confirmed ?? []).map((row: any) => row.proposed_patch?.supersedes_correction_id));
        if ((confirmed ?? []).some((row: any) => !replaced.has(row.id) && numberingConflict(proposedPatch, row.proposed_patch))) {
          return Response.json({ error: "numbering_identifier_conflict" }, { status: 409 });
        }
        displayText = `Update question numbers on page ${selected[0].source.page}. The working and marks stay with their original items.`;
        exceptionStatus = "awaiting_confirmation";
      } else if (numberedMarking && typeof numberedMarking === "object") {
        const value = numberedMarking as Record<string, unknown>;
        const priorId = String(value.numbering_correction_id ?? "");
        const currentId = String(value.current_id ?? "");
        const targetId = String(value.target_id ?? "");
        const sourceBlock = value.source_block_index;
        if (!UUID_RE.test(priorId) || !QUESTION_ID_RE.test(currentId) || !QUESTION_ID_RE.test(targetId) ||
            !Number.isInteger(sourceBlock) || value.supersedes_correction_id) {
          return Response.json({ error: "numbered_marking_source_missing" }, { status: 400 });
        }
        const { data: confirmed, error: correctionsError } = await ctx.supabaseAdmin.from("corrections")
          .select("id,proposed_patch").eq("job_id", jobId).eq("confirmation_status", "confirmed");
        if (correctionsError) return Response.json({ error: "prior_correction_lookup_failed" }, { status: 502 });
        const prior = (confirmed ?? []).find((row: any) => row.id === priorId);
        const member = matchingNumberingMember(prior?.proposed_patch, currentId, targetId, sourceBlock);
        if (!member || (confirmed ?? []).some((row: any) => row.proposed_patch?.supersedes_correction_id === priorId)) {
          return Response.json({ error: "numbered_marking_source_missing" }, { status: 409 });
        }
        const structure = await loadStructure(ctx, job.user_id, jobId);
        const locator = member.source_locator;
        const questions = Array.isArray(structure?.questions) ? structure.questions : [];
        const rows = questions.filter((q: any) => questionMatchesNumberingSource(q, {
          printed: currentId, page: locator.source_page, block: sourceBlock,
          offset: locator.source_character_offset, heading: String(locator.parent_heading),
        }, targetId));
        if (rows.length !== 1 || (rows[0].source_line_hash ?? await normalizedSourceLineHash(rows[0].source_line)) !== locator.source_line_hash) {
          return Response.json({ error: "numbered_marking_source_missing" }, { status: 409 });
        }
        const previous = [...(confirmed ?? [])].reverse().find((row: any) =>
          row.proposed_patch?.numbering_correction_id === priorId && row.proposed_patch?.target_id === targetId &&
          !(confirmed ?? []).some((other: any) => other.proposed_patch?.supersedes_correction_id === row.id));
        const marking = String(value.marking_text ?? "").trim();
        const questionText = typeof value.question_text === "string" ? value.question_text.trim() : "";
        const lines = Array.isArray(value.solution_lines)
          ? value.solution_lines.filter(line => typeof line === "string").map(line => line.trim()).filter(Boolean) : [];
        if ((!marking && !questionText && !lines.length) || questionText.length > 2000 ||
            lines.length > 80 || lines.some(line => line.length > 1000)) {
          return Response.json({ error: "invalid_content_correction" }, { status: 400 });
        }
        const parsed = marking ? parseMarkingScheme(marking, ordinaryMathSemanticProfile(rows[0], {})) : null;
        if (marking && (!parsed || !Number.isInteger(rows[0].printed_marks) || parsed.total !== rows[0].printed_marks)) {
          return Response.json({ error: "invalid_numbered_marking_total" }, { status: 400 });
        }
        const old = previous?.proposed_patch;
        proposedPatch = {
          schema_version: "1.0", operation: "replace_item_content", category: "teacher_initiated_item_edit",
          source_exception_category: exception.category, affected_id: targetId, target_id: targetId,
          source_block_index: sourceBlock, source_locator: locator, numbering_correction_id: priorId,
          reconciliation_scope: "teacher_initiated_item", reinterpretation_method: "structured_numbered_marking",
          question_text: questionText || old?.question_text || null,
          solution_lines: lines.length ? lines : old?.solution_lines ?? [],
          ...(parsed ? { printed_marks: parsed.total, expected_total: parsed.total,
            mark_points: parsed.points, mark_calculation_mode: parsed.mode }
            : old?.mark_points?.length ? { printed_marks: old.printed_marks, expected_total: old.expected_total,
              mark_points: old.mark_points, mark_calculation_mode: old.mark_calculation_mode } : {}),
          ...(previous ? { supersedes_correction_id: previous.id, supersession_reason: "teacher_amended_previous_change" } : {}),
        };
        displayText = `Update ${parsed ? `the ${parsed.total}-mark scheme${questionText || lines.length ? " and memo content" : ""}` : "the memo content"} for Question ${targetId}. The saved numbering change is kept.`;
        exceptionStatus = "awaiting_confirmation";
      } else if (numbering && typeof numbering === "object") {
        const value = numbering as Record<string, unknown>;
        const currentId = typeof value.current_id === "string" ? value.current_id.trim() : "";
        const correctId = typeof value.correct_id === "string" ? value.correct_id.trim() : "";
        const suppliedSourceIndex = value.source_block_index == null ? null : Number(value.source_block_index);
        const teacherInitiated = value.teacher_initiated === true;
        const affectedId = String(exception.affected_id ?? "");
        const inReviewScope = teacherInitiated || currentId === affectedId || (
          exception.category === "question_total_mismatch" &&
          QUESTION_ID_RE.test(affectedId) && currentId.startsWith(`${affectedId}.`)
        );
        const structure = await loadStructure(ctx, job.user_id, jobId);
        const questions = Array.isArray(structure?.questions) ? structure.questions : [];
        const sourceMatches = questions.filter((entry) => entry && typeof entry === "object" && String((entry as Record<string, unknown>).question_id ?? "") === currentId);
        if (sourceMatches.length > 1 && suppliedSourceIndex === null) {
          return Response.json({ error: "ambiguous_numbering_source", current_id: currentId }, { status: 409 });
        }
        if (suppliedSourceIndex !== null && (!Number.isInteger(suppliedSourceIndex) || suppliedSourceIndex < 0)) {
          return Response.json({ error: "invalid_numbering_source_locator" }, { status: 400 });
        }
        const selectedMatches = suppliedSourceIndex === null ? sourceMatches : sourceMatches.filter((entry) =>
          Number((entry as Record<string, unknown>).source_block_index) === suppliedSourceIndex
        );
        const selected = selectedMatches.length === 1 ? selectedMatches[0] as Record<string, unknown> : null;
        const selectedSourceIndex = selected?.source_block_index == null ? null : Number(selected.source_block_index);
        const selectedLineHash = typeof selected?.source_line_hash === "string" && /^[0-9a-f]{64}$/.test(selected.source_line_hash)
          ? selected.source_line_hash : await normalizedSourceLineHash(selected?.source_line);
        const replacementConflict = questions.some((entry) => entry && typeof entry === "object" && entry !== selected && String((entry as Record<string, unknown>).question_id ?? "") === correctId);
        if (!QUESTION_ID_RE.test(currentId) || !QUESTION_ID_RE.test(correctId) || currentId === correctId || !inReviewScope || !selected || replacementConflict || (sourceMatches.length > 1 && (!Number.isInteger(selectedSourceIndex) || Number(selectedSourceIndex) < 0))) {
          return Response.json({ error: replacementConflict ? "numbering_identifier_conflict" : "invalid_numbering_correction" }, { status: 400 });
        }
        proposedPatch = {
          schema_version: "1.0",
          operation: "rename_question_identifier",
          category: teacherInitiated ? "suspicious_question_identifier" : exception.category,
          source_exception_category: exception.category,
          affected_id: currentId,
          source_id: currentId,
          target_id: correctId,
          replacement_id: correctId,
          ...(selectedSourceIndex === null ? {} : { source_block_index: selectedSourceIndex }),
          source_locator: {
            schema_version: "1.0",
            source_question_id: String(selected?.source_question_id ?? selected?.question_id ?? currentId),
            source_page: selected?.source_page ?? null,
            parent_heading: selected?.source_heading_major ?? null,
            source_line_hash: selectedLineHash,
            source_character_offset: selected?.source_character_offset ?? null,
            original_source_block_index: selectedSourceIndex,
          },
          correction_scope: teacherInitiated ? "teacher_initiated_item" : "numbering_only",
          reinterpretation_method: "deterministic_structured_numbering_editor",
        };
        const occurrence = sourceMatches.length > 1
          ? ` — Question ${String(selected?.source_heading_major ?? currentId.split(".")[0])}, page ${String(selected?.source_page ?? "unknown")}`
          : "";
        displayText = `Rename Question ${currentId}${occurrence} → Question ${correctId}`;
        exceptionStatus = "awaiting_confirmation";
      } else if (parentResolution && typeof parentResolution === "object") {
        if (exception.category !== "question_total_mismatch" || !/^\d{1,2}$/.test(String(exception.affected_id ?? ""))) {
          return Response.json({ error: "parent_reconciliation_category_mismatch" }, { status: 400 });
        }
        const value = parentResolution as Record<string, unknown>;
        const submittedEffectiveTotal = Number(value.effective_total ?? value.computed_total);
        const message = String(exception.message ?? "");
        if (value.choice !== "source_wrong" || !Number.isInteger(submittedEffectiveTotal) || submittedEffectiveTotal < 1 || submittedEffectiveTotal > 999) {
          return Response.json({ error: "invalid_parent_reconciliation" }, { status: 400 });
        }
        const structure = await loadStructure(ctx, job.user_id, jobId);
        if (!structure) return Response.json({ error: "effective_parent_total_unavailable" }, { status: 409 });
        let correctionQuery = ctx.supabaseAdmin.from("corrections")
          .select("id,proposed_patch,confirmed_at")
          .eq("job_id", jobId).eq("confirmation_status", "confirmed").is("applied_at", null)
          .order("confirmed_at", { ascending: true });
        if (job.started_at) correctionQuery = correctionQuery.gte("confirmed_at", job.started_at);
        const { data: confirmedRows, error: correctionError } = await correctionQuery;
        if (correctionError) return Response.json({ error: "effective_parent_total_unavailable" }, { status: 502 });
        let serverEffectiveTotal: number;
        try {
          serverEffectiveTotal = effectiveChildTotal(structure, confirmedRows ?? [], String(exception.affected_id));
        } catch {
          return Response.json({ error: "invalid_effective_parent_state" }, { status: 409 });
        }
        if (submittedEffectiveTotal !== serverEffectiveTotal) {
          return Response.json({ error: "stale_review_state", effective_total: serverEffectiveTotal }, { status: 409 });
        }
        const sourceMatch = message.match(/observed\s+(?:sub)?total\s*(?:is|=|:)?\s*(-?\d+(?:\.\d+)?)/i) ?? message.match(/source\s+(?:sub)?total\s*(?:is|=|:)?\s*(-?\d+(?:\.\d+)?)/i);
        const originalMatch = message.match(/computed(?:\s+(?:sub)?total)?\s*(?:is|=|:)?\s*(-?\d+(?:\.\d+)?)/i) ?? message.match(/converter(?:\s+calculated)?\s+(?:sub)?total\s*(?:is|=|:)?\s*(-?\d+(?:\.\d+)?)/i);
        proposedPatch = { schema_version: "1.0", operation: "set_question_subtotal", category: exception.category, affected_id: exception.affected_id, target_id: exception.affected_id, subtotal: serverEffectiveTotal, source_subtotal: sourceMatch ? Number(sourceMatch[1]) : null, original_converter_total: originalMatch ? Number(originalMatch[1]) : null, effective_child_total: serverEffectiveTotal, reinterpretation_method: "deterministic_parent_ledger" };
        displayText = `Question ${exception.affected_id}: change the printed subtotal${sourceMatch ? ` from ${Number(sourceMatch[1])}` : ""} to ${serverEffectiveTotal}, the current effective child total. No child marks will change.`;
        exceptionStatus = "awaiting_confirmation";
      } else if (missingChild && typeof missingChild === "object") {
        const parentId = String(exception.affected_id ?? "");
        if (exception.category !== "question_total_mismatch" || !QUESTION_ID_RE.test(parentId)) {
          return Response.json({ error: "missing_child_category_mismatch" }, { status: 400 });
        }
        const value = missingChild as Record<string, unknown>;
        const suppliedParent = typeof value.parent_id === "string" ? value.parent_id.trim() : "";
        const questionId = typeof value.question_id === "string" ? value.question_id.trim() : "";
        const markingText = typeof value.marking_text === "string" ? value.marking_text.trim() : "";
        const printedMarks = Number(value.printed_marks);
        const sourceBlockIndex = value.source_block_index == null ? null : Number(value.source_block_index);
        const structure = await loadStructure(ctx, job.user_id, jobId);
        const questions = Array.isArray(structure?.questions) ? structure.questions : [];
        const duplicate = questions.some((entry) => entry && typeof entry === "object" && String((entry as Record<string, unknown>).question_id ?? "") === questionId);
        const parsed = parseMarkingScheme(markingText, ordinaryMathSemanticProfile(undefined, {}));
        if (suppliedParent !== parentId || !QUESTION_ID_RE.test(questionId) || !questionId.startsWith(`${parentId}.`) || questionId === parentId || duplicate || !Number.isInteger(printedMarks) || printedMarks < 1 || printedMarks > 999 || !parsed || parsed.total !== printedMarks || (sourceBlockIndex !== null && (!Number.isInteger(sourceBlockIndex) || sourceBlockIndex < 0))) {
          return Response.json({ error: duplicate ? "missing_child_identifier_conflict" : "invalid_missing_child" }, { status: 400 });
        }
        proposedPatch = {
          schema_version: "1.0",
          operation: "insert_missing_child_question",
          category: exception.category,
          affected_id: parentId,
          parent_id: parentId,
          target_id: questionId,
          question_id: questionId,
          printed_marks: printedMarks,
          mark_points: parsed.points,
          expected_total: parsed.total,
          mark_calculation_mode: parsed.mode,
          ...(sourceBlockIndex === null ? {} : { source_block_index: sourceBlockIndex }),
          reconciliation_scope: "missing_child",
          reinterpretation_method: "structured_missing_child_editor",
        };
        displayText = `Add Question ${questionId} to Question ${parentId} with the supplied ${parsed.total}-mark scheme.`;
        exceptionStatus = "awaiting_confirmation";
      } else if (childRepair && typeof childRepair === "object") {
        const affectedId = String(exception.affected_id ?? "");
        const parentReview = exception.category === "question_total_mismatch";
        const directItemReview = ["item_total_mismatch", "mark_arithmetic_mismatch", "visual_mark_change_review"].includes(exception.category);
        const value = childRepair as Record<string, unknown>;
        const teacherInitiated = value.teacher_initiated === true;
        let validatedVisualMark: any = null;
        if (exception.category === "visual_mark_change_review") {
          if (!visualMarkChange || typeof visualMarkChange !== "object") return Response.json({ error: "visual_mark_change_unit_required" }, { status: 400 });
          validatedVisualMark = await validateVisualMarkChangeUnit(ctx, job, exception, visualMarkChange as Record<string, unknown>);
          if (!validatedVisualMark.ok) return Response.json({ error: validatedVisualMark.error }, { status: validatedVisualMark.status });
          if (!["USE", "MANUAL"].includes(validatedVisualMark.decision)) return Response.json({ error: "invalid_visual_mark_change_decision" }, { status: 400 });
        } else if (visualMarkChange) return Response.json({ error: "visual_mark_change_category_mismatch" }, { status: 400 });
        if (!teacherInitiated && ((!parentReview && !directItemReview) || !QUESTION_ID_RE.test(affectedId))) {
          return Response.json({ error: "child_repair_category_mismatch" }, { status: 400 });
        }
        const suppliedSourceIndex = value.source_block_index == null ? null : Number(value.source_block_index);
        const supersedesCorrectionId = typeof value.supersedes_correction_id === "string" ? value.supersedes_correction_id.trim() : "";
        const targetId = typeof value.target_id === "string" ? value.target_id.trim() : "";
        const replacementId = typeof value.replacement_id === "string" ? value.replacement_id.trim() : "";
        const markingText = typeof value.marking_text === "string" ? value.marking_text.trim() : "";
        const printedMarks = value.printed_marks == null || value.printed_marks === "" ? null : Number(value.printed_marks);
        const parentId = parentReview ? affectedId : affectedId.split(".")[0];
        const withinScope = (id: string) => teacherInitiated ? true : parentReview
          ? id.startsWith(`${parentId}.`) && id !== parentId
          : id === affectedId || (id.split(".")[0] === parentId && id !== parentId);
        const structure = await loadStructure(ctx, job.user_id, jobId);
        const questions = Array.isArray(structure?.questions) ? structure.questions : [];
        const matches = questions.filter((entry) => entry && typeof entry === "object" && String((entry as Record<string, unknown>).question_id ?? "") === targetId) as Record<string, unknown>[];
        const selected = suppliedSourceIndex === null ? matches : matches.filter((entry) => Number(entry.source_block_index) === suppliedSourceIndex);
        const question = selected.length === 1 ? selected[0] : undefined;
        const selectedSourceIndex = question?.source_block_index == null ? null : Number(question.source_block_index);
        const replacementConflict = replacementId !== targetId && questions.some((entry) => entry && typeof entry === "object" && entry !== question && String((entry as Record<string, unknown>).question_id ?? "") === replacementId);
        const existingParsedItem = teacherInitiated && targetId === replacementId &&
          value.restore_source_state !== true && suppliedSourceIndex !== null &&
          PARSED_CONTENT_QUESTION_ID_RE.test(targetId);
        if ((!existingParsedItem && (!QUESTION_ID_RE.test(targetId) || !QUESTION_ID_RE.test(replacementId))) || !withinScope(targetId) || !withinScope(replacementId) || (!teacherInitiated && directItemReview && targetId !== affectedId) || !question || replacementConflict || (suppliedSourceIndex !== null && (!Number.isInteger(suppliedSourceIndex) || suppliedSourceIndex < 0))) {
          return Response.json({ error: "invalid_child_repair_target" }, { status: 400 });
        }
        let priorPatch: Record<string, unknown> | null = null;
        let priorIsEffective = false;
        if (supersedesCorrectionId) {
          const { data: prior } = await ctx.supabaseAdmin.from("corrections")
            .select("id,job_id,proposed_patch,confirmation_status,applied_at")
            .eq("id", supersedesCorrectionId).eq("job_id", jobId).maybeSingle();
          priorPatch = prior?.proposed_patch && typeof prior.proposed_patch === "object" ? prior.proposed_patch as Record<string, unknown> : null;
          if (numberingMembers(priorPatch).length) {
            return Response.json({ error: "numbered_marking_requires_separate_change" }, { status: 400 });
          }
          const priorOccurrenceMatches = correctionPredecessorMatchesSource({
            prior,
            targetId,
            questionSourceIndex: question.source_block_index,
            matchingOccurrenceCount: matches.length,
          });
          if (!UUID_RE.test(supersedesCorrectionId) || !priorOccurrenceMatches) {
            return Response.json({ error: "prior_correction_not_revisable" }, { status: 400 });
          }
          const { data: confirmedRows, error: confirmedError } = await ctx.supabaseAdmin.from("corrections")
            .select("id,proposed_patch").eq("job_id", jobId)
            .eq("confirmation_status", "confirmed");
          if (confirmedError) return Response.json({ error: "prior_correction_lookup_failed" }, { status: 502 });
          priorIsEffective = !(confirmedRows ?? []).some((row: any) =>
            String(row.id ?? "") !== supersedesCorrectionId &&
            String(row.proposed_patch?.supersedes_correction_id ?? "") === supersedesCorrectionId
          );
          if (!priorIsEffective) {
            return Response.json({ error: "prior_correction_not_revisable" }, { status: 400 });
          }
        }
        const renameRequested = replacementId !== targetId;
        const restorationRequested = value.restore_source_state === true;
        if (restorationRequested) {
          const normalized = await loadNormalized(ctx, job.user_id, jobId);
          const immutableSource = selectedSourceIndex === null ? null
            : immutableSourceStateForQuestionOccurrence(normalized, targetId, selectedSourceIndex);
          const restoration = validateSourceRestoration({
            targetId,
            replacementId,
            printedMarks,
            markingText,
            supersedesCorrectionId,
            priorIsEffective,
            immutableSource,
          });
          if (!restoration.ok) {
            return Response.json({ error: "invalid_source_restoration", reason: restoration.error }, { status: 400 });
          }
          const priorPoints = Array.isArray(priorPatch?.mark_points) ? priorPatch.mark_points : [];
          proposedPatch = {
            schema_version: "1.0",
            operation: "withdraw_confirmed_correction",
            category: teacherInitiated ? "teacher_initiated_item_edit" : exception.category,
            source_exception_category: exception.category,
            affected_id: targetId,
            target_id: targetId,
            ...(selectedSourceIndex === null ? {} : { source_block_index: selectedSourceIndex }),
            supersedes_correction_id: supersedesCorrectionId,
            supersession_reason: "teacher_restored_source_state",
            source_restoration: true,
            previous_expected_total: priorPatch?.expected_total ?? priorPatch?.printed_marks ?? null,
            previous_mark_points: priorPoints,
            reconciliation_scope: teacherInitiated ? "teacher_initiated_item" : parentReview ? "suspicious_child" : "bounded_item_editor",
            reinterpretation_method: "structured_source_restoration_amendment",
          };
          displayText = `Question ${targetId}: restore the original memo state with no direct mark allocation. The earlier saved version remains in the audit history.`;
          exceptionStatus = "awaiting_confirmation";
        } else {
          let parsed: ReturnType<typeof parseMarkingScheme> = null;
          if (markingText) parsed = parseMarkingScheme(markingText, ordinaryMathSemanticProfile(question, {}));
          if ((!renameRequested && !parsed) || (markingText && (!Number.isInteger(printedMarks) || Number(printedMarks) < 1 || Number(printedMarks) > 999 || !parsed || parsed.total !== printedMarks)) || (!markingText && printedMarks !== null)) {
            return Response.json({ error: "invalid_child_repair" }, { status: 400 });
          }
          if (validatedVisualMark?.decision === "USE" && printedMarks !== validatedVisualMark.selectedValue) {
            return Response.json({ error: "visual_mark_change_selected_value_mismatch" }, { status: 400 });
          }
          proposedPatch = {
            schema_version: "1.0",
            operation: "replace_item_content",
            category: teacherInitiated ? "teacher_initiated_item_edit" : exception.category,
            source_exception_category: exception.category,
            affected_id: teacherInitiated ? targetId : affectedId,
            target_id: targetId,
            replacement_id: replacementId,
            ...(selectedSourceIndex === null ? {} : { source_block_index: selectedSourceIndex }),
            question_text: null,
            solution_lines: [],
            ...(parsed ? {
              printed_marks: printedMarks,
              mark_points: parsed.points,
              expected_total: parsed.total,
              mark_calculation_mode: parsed.mode,
            } : {}),
            ...(supersedesCorrectionId ? {
              supersedes_correction_id: supersedesCorrectionId,
              supersession_reason: "teacher_amended_previous_change",
              previous_expected_total: priorPatch?.expected_total ?? priorPatch?.printed_marks ?? null,
            } : {}),
            reconciliation_scope: teacherInitiated ? "teacher_initiated_item" : parentReview ? "suspicious_child" : "bounded_item_editor",
            reinterpretation_method: "structured_child_repair_editor",
            ...(validatedVisualMark ? {
              visual_mark_change_decision: validatedVisualMark.decision,
              visual_mark_change_review_unit_id: validatedVisualMark.reviewUnitId,
              visual_mark_change_rendered_asset_ref: validatedVisualMark.asset,
              visual_mark_change_source_page: validatedVisualMark.page,
              visual_mark_change_level: validatedVisualMark.level,
              visual_mark_change_printed_value: validatedVisualMark.printedValue,
              visual_mark_change_selected_value: validatedVisualMark.selectedValue,
              visual_mark_change_candidates: validatedVisualMark.candidates,
              visual_mark_change_raw_observation_count: validatedVisualMark.rawCount,
              visual_mark_change_member_exception_ids: validatedVisualMark.memberIds,
              visual_mark_change_evidence_ids: validatedVisualMark.evidenceIds,
            } : {}),
          };
          const actions = [renameRequested ? `rename it to ${replacementId}` : "keep its identifier", parsed ? `use the supplied ${parsed.total}-mark scheme` : "keep its marks"].join(" and ");
          displayText = supersedesCorrectionId
            ? `Replace the currently staged correction for Question ${targetId}: ${actions}. The earlier correction remains in the audit history.`
            : `Question ${targetId}: ${actions}.`;
          exceptionStatus = "awaiting_confirmation";
        }
      } else if (allocationResolution && typeof allocationResolution === "object") {
        if (exception.category !== "question_allocation_pairing_ambiguous") {
          return Response.json({ error: "allocation_resolution_category_mismatch" }, { status: 400 });
        }
        const targets = compositeQuestionIds(exception.affected_id);
        const value = allocationResolution as Record<string, unknown>;
        const allocations = Array.isArray(value.allocations) ? value.allocations : [];
        const suppliedIds = allocations.map((entry) => {
          const item = entry && typeof entry === "object" ? entry as Record<string, unknown> : {};
          return typeof item.question_id === "string" ? item.question_id.trim() : "";
        });
        if (!targets || suppliedIds.length !== targets.length || suppliedIds.some((id, index) => id !== targets[index]) || new Set(suppliedIds).size !== targets.length) {
          return Response.json({ error: "invalid_allocation_target_set" }, { status: 400 });
        }
        const validated: {
          question_id: string; printed_marks: number; marking_text: string;
          mark_points: Record<string, unknown>[]; mark_calculation_mode: string;
        }[] = [];
        for (let index = 0; index < allocations.length; index += 1) {
          const item = allocations[index] as Record<string, unknown>;
          const printedMarks = Number(item.printed_marks);
          const markingText = typeof item.marking_text === "string" ? item.marking_text.trim() : "";
          const structure = await loadStructure(ctx, job.user_id, jobId);
          const questions = Array.isArray(structure?.questions) ? structure.questions : [];
          const question = questions.find((entry) => entry && typeof entry === "object" && String((entry as Record<string, unknown>).question_id ?? "") === targets[index]) as Record<string, unknown> | undefined;
          const profile = ordinaryMathSemanticProfile(question, {});
          const parsed = parseMarkingScheme(markingText, profile);
          if (!Number.isInteger(printedMarks) || printedMarks < 1 || printedMarks > 999 || !parsed || parsed.total !== printedMarks) {
            return Response.json({ error: "invalid_allocation_marking", question_id: targets[index] }, { status: 400 });
          }
          validated.push({
            question_id: targets[index],
            printed_marks: printedMarks,
            marking_text: parsed.normalizedText,
            mark_points: parsed.points,
            mark_calculation_mode: parsed.mode,
          });
        }
        proposedPatch = {
          schema_version: "1.0",
          operation: "resolve_question_allocation_pairing",
          category: exception.category,
          affected_id: exception.affected_id,
          allocations: validated,
          reinterpretation_method: "structured_allocation_editor",
        };
        displayText = `Allocate the shared source row across ${targets.length} questions: ${validated.map((item) => `${item.question_id} = ${item.printed_marks}`).join(", ")}.`;
        exceptionStatus = "awaiting_confirmation";
      } else if (content && typeof content === "object") {
        if (exception.category === "question_allocation_pairing_ambiguous") {
          return Response.json({ error: "grouped_allocation_requires_structured_editor" }, { status: 400 });
        }
        const value = content as Record<string, unknown>;
        const teacherInitiated = value.teacher_initiated === true;
        const targetId = typeof value.target_id === "string" ? value.target_id.trim() : "";
        const questionText = typeof value.question_text === "string" ? value.question_text.trim() : "";
        const solutionLines = Array.isArray(value.solution_lines)
          ? value.solution_lines.filter((line) => typeof line === "string").map((line) => String(line).trim()).filter(Boolean)
          : [];
        const rawPoints = Array.isArray(value.mark_points) ? value.mark_points : [];
        const structure = await loadStructure(ctx, job.user_id, jobId);
        const questions = Array.isArray(structure?.questions) ? structure.questions : [];
        const candidates = questions.filter((entry: any) => entry?.question_id === targetId);
        const applicable = candidates.filter((entry: any) =>
          candidates.length === 1 || (entry.source_block_index === value.source_block_index &&
            (teacherInitiated || (exception.suggestions ?? []).some((hint: any) =>
              hint.source_block_index === entry.source_block_index && hint.source_page === entry.source_page))));
        const question = applicable.length === 1 ? applicable[0] as Record<string, unknown> : undefined;
        const profile = ordinaryMathSemanticProfile(question, {});
        const sourceReview = ["source_marking_clarification", "source_guideline_unverified"].includes(exception.category) &&
          !teacherInitiated && (exception.suggestions ?? []).some((hint: any) => hint.clarification &&
            hint.source_block_index === question?.source_block_index && hint.source_page === question?.source_page);
        const figureAssets = sourceReview && Array.isArray(question?.source_review_assets) ? question.source_review_assets : [];
        let figureSelection: { path: string; bounds: number[] } | null = null;
        if (value.figure_selection !== undefined || figureAssets.length) {
          const selection = value.figure_selection as Record<string, unknown> | undefined;
          const path = typeof selection?.path === "string" ? selection.path : "";
          const bounds = selection?.bounds;
          const selected = figureAssets.filter((asset: any) => asset.path === path && asset.page === question?.source_page);
          if (selected.length !== 1 || !Array.isArray(bounds) || bounds.length !== 4 ||
              bounds.some((n) => !Number.isInteger(n) || n < 0 || n > 1000) || bounds[2] <= bounds[0] || bounds[3] <= bounds[1]) {
            return Response.json({error: "invalid_source_figure_selection"}, {status: 400});
          }
          const [x0,y0,x1,y1] = selected[0].render_bbox;
          const [left,top,right,bottom] = selected[0].owned_bbox;
          if (x0+(x1-x0)*bounds[0]/1000 < left || y0+(y1-y0)*bounds[1]/1000 < top ||
              x0+(x1-x0)*bounds[2]/1000 > right || y0+(y1-y0)*bounds[3]/1000 > bottom) {
            return Response.json({error: "invalid_source_figure_selection"}, {status: 400});
          }
          figureSelection = {path, bounds};
        }
        const markPoints = rawPoints.map((point) => {
          const item = point && typeof point === "object" ? point as Record<string, unknown> : {};
          const code = typeof item.code === "string" ? item.code.toUpperCase() : "";
          const descriptor = typeof item.descriptor === "string" ? item.descriptor.trim() : "";
          return {
            count: Number(item.count),
            code,
            descriptor,
            semantic: markSemantic(code, descriptor, profile),
            source: typeof item.source === "string" ? item.source.trim() : "",
            notation: "teacher_confirmed",
            ...(sourceReview ? { alternative: Number(item.alternative ?? 0) } : {}),
          };
        });
        const invalidTarget = !PARSED_CONTENT_QUESTION_ID_RE.test(targetId) || !question ||
          (!QUESTION_ID_RE.test(targetId) && value.source_block_index !== question.source_block_index) || (
          !teacherInitiated && typeof exception.affected_id === "string" &&
          PARSED_CONTENT_QUESTION_ID_RE.test(exception.affected_id) && targetId !== exception.affected_id
        );
        const sourceCorrectionRequired = exception.category === "mathematical_consistency_conflict" ||
          (Array.isArray(exception.suggestions) && exception.suggestions.some((item: any) => item?.guideline_provider_decision === "source_issue"));
        const invalidContent = (!questionText && !solutionLines.length && !figureSelection && (!markPoints.length || sourceCorrectionRequired)) || questionText.length > 2000 ||
          solutionLines.length > 80 || solutionLines.some((line) => line.length > 1000);
        const invalidMarks = markPoints.some((point) =>
          !Number.isInteger(point.count) || point.count < 1 || point.count > 10 ||
          !MARK_CODES.has(point.code) || !profile.allowedCodes.has(point.code) || !point.descriptor || !point.source
        );
        if (invalidTarget || invalidContent || invalidMarks) {
          return Response.json({ error: "invalid_content_correction" }, { status: 400 });
        }
        const conditionalAccuracy = !sourceReview && markPoints.length >= 2 && markPoints.every((point) =>
          ["A", "CA"].includes(point.code) && /\bcorrect\b/i.test(point.descriptor)
        );
        const branchCount = 1 + solutionLines.filter((line) => /^OR$/i.test(line)).length;
        const branchTotals = Array.from({length: branchCount}, (_, index) =>
          markPoints.filter((point) => point.alternative === index).reduce((total, point) => total + point.count, 0));
        if (sourceReview && Number.isInteger(question?.printed_marks) && (
            markPoints.some((point) => !Number.isInteger(point.alternative) || point.alternative! < 0 || point.alternative! >= branchCount) ||
            branchTotals.some((total) => total !== question?.printed_marks))) {
          return Response.json({ error: "invalid_content_marking_total" }, { status: 400 });
        }
        const expectedTotal = conditionalAccuracy
          ? Math.max(...markPoints.map((point) => point.count))
          : sourceReview ? Math.max(...branchTotals) : markPoints.reduce((total, point) => total + point.count, 0);
        if (!figureSelection && !questionText && !solutionLines.length &&
            (!Number.isInteger(question?.printed_marks) || expectedTotal !== question?.printed_marks)) {
          return Response.json({ error: "invalid_content_marking_total" }, { status: 400 });
        }
        proposedPatch = {
          schema_version: "1.0",
          operation: "replace_item_content",
          category: teacherInitiated ? "teacher_initiated_item_edit" : exception.category,
          source_exception_category: exception.category,
          affected_id: teacherInitiated ? targetId : exception.affected_id,
          target_id: targetId,
          source_block_index: Number(question?.source_block_index),
          question_text: questionText || null,
          solution_lines: solutionLines,
          ...(figureSelection ? {figure_selection: figureSelection} : {}),
          ...(markPoints.length ? {
            printed_marks: expectedTotal,
            mark_points: markPoints,
            expected_total: expectedTotal,
            mark_calculation_mode: sourceReview && branchCount > 1 ? "alternative_max" : conditionalAccuracy ? "conditional_accuracy" : "additive",
          } : {}),
          correction_scope: teacherInitiated ? "teacher_initiated_item" : "content",
          reinterpretation_method: "structured_content_editor",
        };
        displayText = `Update Question ${targetId}${markPoints.length ? " with the supplied marking scheme" : ""}${figureSelection ? " and the selected original figure" : ""}.`;
        exceptionStatus = "awaiting_confirmation";
      } else {
        if (exception.category === "question_allocation_pairing_ambiguous") {
          return Response.json({ error: "grouped_allocation_requires_structured_editor" }, { status: 400 });
        }
        // Ordinary typed text remains evidence and uses the interpretation ladder.
        exceptionStatus = "awaiting_reinterpretation";
      }
    } else {
      storagePath = typeof body.storage_path === "string" ? body.storage_path : "";
      const prefix = `${job.user_id}/${jobId}/corrections/${correctionId}/`;
      if (!storagePath.startsWith(prefix) || storagePath.length > 700) {
        return Response.json({ error: "invalid_storage_path" }, { status: 400 });
      }
      const { error: fileError } = await ctx.supabaseAdmin.storage
        .from("memo-files").download(storagePath);
      if (fileError) return Response.json({ error: "correction_file_not_found" }, { status: 400 });
      displayText = inputKind === "photo"
        ? "New correction photograph received; reinterpretation required."
        : "New correction file received; reinterpretation required.";
    }

    const now = new Date().toISOString();
    const { data: correction, error: insertError } = await ctx.supabaseAdmin
      .from("corrections")
      .insert({
        id: correctionId, job_id: jobId, user_id: job.user_id,
        exception_id: exceptionId, input_kind: inputKind,
        typed_text: typedText, storage_path: storagePath,
        display_text: displayText, proposed_patch: proposedPatch,
        confirmation_status: "pending", updated_at: now,
      })
      .select("id,job_id,exception_id,input_kind,display_text,proposed_patch,confirmation_status,created_at")
      .single();
    if (insertError) {
      console.error("correction insert failed", insertError.code);
      return Response.json({ error: "correction_insert_failed" }, { status: 502 });
    }

    await ctx.supabaseAdmin.from("exceptions").update({
      status: exceptionStatus, updated_at: now,
    }).eq("id", exceptionId).eq("job_id", jobId);

    await ctx.supabaseAdmin.from("jobs").update({
      status: "correction_pending",
      stage: exceptionStatus === "awaiting_confirmation"
        ? "phase7_awaiting_confirmation"
        : "phase7_awaiting_reinterpretation",
      review_required: true, updated_at: now,
    }).eq("id", jobId).in("status", ["needs_review", "correction_pending"]);

    await ctx.supabaseAdmin.from("job_events").insert({
      job_id: jobId, user_id: job.user_id,
      event_type: "phase7_correction_submitted",
      stage: exceptionStatus,
      payload: {
        correction_id: correctionId, exception_id: exceptionId,
        input_kind: inputKind, confirmation_ready: proposedPatch !== null,
      },
    });

    let reinterpretationDispatched: boolean | null = null;
    if (proposedPatch === null) {
      reinterpretationDispatched = await dispatchReinterpretation(
        ctx, correctionId, jobId, job.user_id
      );
    }

    return Response.json({
      ok: true, correction, exception_status: exceptionStatus,
      confirmation_ready: proposedPatch !== null,
      reinterpretation_dispatched: reinterpretationDispatched,
    }, { status: 201 });
  }),
};
