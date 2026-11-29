import "jsr:@supabase/functions-js/edge-runtime.d.ts";
import { withSupabase } from "npm:@supabase/server@^1";
import { matchingNumberingMember, numberingConflict, numberingMembers } from "../_shared/numbering-review.mjs";
import { HISTORY_OPERATION, historyTargetsOverlap } from "../_shared/review-history.mjs";

const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i;

function stagedTarget(patch: Record<string, unknown> | null): string | null {
  if (!patch) return null;
  const operation = String(patch.operation ?? "");
  if (operation === HISTORY_OPERATION) return "review-history";
  if (operation === "resolve_mark_semantic_conflict") return `semantic:${String(patch.candidate_id ?? "")}`;
  if (operation === "resolve_question_allocation_pairing") {
    const ids = Array.isArray(patch.allocations) ? patch.allocations.map((item: any) => String(item?.question_id ?? "")).sort() : [];
    return ids.length ? `allocation:${ids.join(",")}` : null;
  }
  if (operation === "resolve_visual_evidence_association") return `visual:${String(patch.review_unit_id ?? "")}`;
  if (patch.visual_mark_change_review_unit_id) return `visual-mark:${String(patch.visual_mark_change_review_unit_id)}`;
  if (operation === "withdraw_confirmed_correction") return `revision:${String(patch.supersedes_correction_id ?? "")}`;
  const target = String(patch.target_id ?? patch.affected_id ?? "");
  const occurrence = patch.source_block_index == null ? "" : `@${String(patch.source_block_index)}`;
  return target ? `question:${target}${occurrence}` : null;
}

async function dispatchJob(ctx: any, jobId: string, userId: string, attemptCount: number) {
  const token = Deno.env.get("GITHUB_TOKEN");
  const repository = Deno.env.get("GITHUB_REPOSITORY") ?? "PBHSVVI/PBHS_MEMO_CONVERTER";
  const ref = Deno.env.get("GITHUB_REF") ?? "main";
  if (!token) return { ok: false, status: 500, error: "server_not_configured" };

  const now = new Date().toISOString();
  const { data: claimed, error: claimError } = await ctx.supabaseAdmin
    .from("jobs")
    .update({
      status: "dispatched", stage: "phase7_redispatch",
      attempt_count: Number(attemptCount ?? 0) + 1,
      dispatched_at: now, updated_at: now,
      error_code: null, error_message: null,
    })
    .eq("id", jobId).eq("status", "correction_confirmed")
    .select("id").maybeSingle();
  if (claimError || !claimed) return { ok: false, status: 409, error: "dispatch_claim_failed" };

  const response = await fetch(
    `https://api.github.com/repos/${repository}/actions/workflows/process-memo.yml/dispatches`,
    {
      method: "POST",
      headers: {
        Authorization: `Bearer ${token}`,
        Accept: "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "Content-Type": "application/json",
        "User-Agent": "PBHS-Memo-Converter-Phase7",
      },
      body: JSON.stringify({ ref, inputs: { job_id: jobId } }),
    },
  );

  if (!response.ok) {
    await ctx.supabaseAdmin.from("jobs").update({
      status: "correction_confirmed", stage: "phase7_dispatch_retry",
      error_code: "GITHUB_DISPATCH_FAILED",
      error_message: `GitHub workflow dispatch returned HTTP ${response.status}`,
      updated_at: new Date().toISOString(),
    }).eq("id", jobId).eq("status", "dispatched");
    return { ok: false, status: 502, error: "github_dispatch_failed" };
  }

  await ctx.supabaseAdmin.from("job_events").insert({
    job_id: jobId, user_id: userId,
    event_type: "phase7_redispatched", stage: "phase7_redispatch",
    payload: { repository, ref },
  });
  return { ok: true, status: 202 };
}

export default {
  fetch: withSupabase({ auth: "user" }, async (req, ctx) => {
    if (req.method !== "POST") return Response.json({ error: "method_not_allowed" }, { status: 405 });

    let body: Record<string, unknown>;
    try { body = await req.json(); }
    catch { return Response.json({ error: "invalid_json" }, { status: 400 }); }

    const correctionId = typeof body.correction_id === "string" && UUID_RE.test(body.correction_id)
      ? body.correction_id : null;
    if (!correctionId) return Response.json({ error: "invalid_correction_id" }, { status: 400 });

    const { data: correction, error } = await ctx.supabase
      .from("corrections")
      .select("id,job_id,user_id,exception_id,display_text,proposed_patch,confirmation_status")
      .eq("id", correctionId).maybeSingle();
    if (error) return Response.json({ error: "correction_lookup_failed" }, { status: 502 });
    if (!correction) return Response.json({ error: "correction_not_found" }, { status: 404 });
    if (correction.confirmation_status !== "pending") {
      return Response.json({ error: "correction_not_pending" }, { status: 409 });
    }
    if (!correction.proposed_patch || !correction.display_text) {
      return Response.json({ error: "reinterpretation_not_ready" }, { status: 409 });
    }

    const { data: exception } = await ctx.supabase
      .from("exceptions").select("id,status,category")
      .eq("id", correction.exception_id).eq("job_id", correction.job_id).maybeSingle();
    if (!exception || exception.status !== "awaiting_confirmation") {
      return Response.json({ error: "exception_not_confirmable" }, { status: 409 });
    }

    // Staging is the safe default. A legacy/advanced caller must explicitly
    // request false to trigger immediate revalidation.
    const deferRevalidation = body.defer_revalidation !== false;
    const patch = correction.proposed_patch as Record<string, unknown>;
    const isFamily = patch.operation === "rename_question_family";
    const familyIds: string[] = isFamily
      ? numberingMembers(patch).map((member: Record<string, unknown>) => String(member.exception_id ?? "")) : [];
    if (isFamily) {
      if (!familyIds.length || familyIds.length !== new Set(familyIds).size ||
          !familyIds.includes(correction.exception_id) || familyIds.some(id => !UUID_RE.test(id))) {
        return Response.json({ error: "invalid_numbering_family" }, { status: 409 });
      }
      const { data: rows, error } = await ctx.supabaseAdmin.from("exceptions").select("id,status")
        .eq("job_id", correction.job_id).in("id", familyIds);
      if (error || rows?.length !== familyIds.length || rows.some((row: any) =>
        row.status !== (row.id === correction.exception_id ? "awaiting_confirmation" : "open"))) {
        return Response.json({ error: "numbering_family_changed", }, { status: 409 });
      }
    }
    const retainParentReview = deferRevalidation && exception.category === "question_total_mismatch" && (
      (patch.operation === "replace_item_content" && patch.reconciliation_scope === "suspicious_child") ||
      (patch.operation === "withdraw_confirmed_correction" && patch.source_restoration === true && patch.reconciliation_scope === "suspicious_child") ||
      (patch.operation === "insert_missing_child_question" && patch.reconciliation_scope === "missing_child") ||
      (patch.operation === "rename_question_identifier" && patch.correction_scope === "numbering_only")
    ) || deferRevalidation && (
      patch.correction_scope === "teacher_initiated_item" ||
      patch.reconciliation_scope === "teacher_initiated_item"
    );
    if (deferRevalidation) {
      const { data: currentJob } = await ctx.supabaseAdmin.from("jobs")
        .select("started_at").eq("id", correction.job_id).maybeSingle();
      let stagedQuery = ctx.supabaseAdmin.from("corrections")
        .select("id,proposed_patch,confirmed_at").eq("job_id", correction.job_id)
        .eq("confirmation_status", "confirmed").is("applied_at", null);
      if (currentJob?.started_at) stagedQuery = stagedQuery.gte("confirmed_at", currentJob.started_at);
      const { data: staged, error: stagedError } = await stagedQuery;
      if (stagedError) return Response.json({ error: "staged_correction_lookup_failed" }, { status: 502 });
      const replaced = new Set((staged ?? []).map((row: any) => row.proposed_patch?.supersedes_correction_id));
      const target = stagedTarget(correction.proposed_patch);
      const supersedes = String(patch.supersedes_correction_id ?? "");
      const questionTarget = String(patch.target_id ?? patch.affected_id ?? "");
      const questionSourceIndex = patch.source_block_index == null ? null : Number(patch.source_block_index);
      const linkedSource = (patch.source_locator as Record<string, unknown> | undefined)?.source_question_id;
      const numberingSource = patch.operation === "rename_question_identifier"
        ? `${String(patch.affected_id ?? patch.source_id ?? "")}@${String(patch.source_block_index ?? "")}` : "";
      const conflict = (staged ?? []).some((item: any) => {
        if (String(item.id ?? "") === supersedes || replaced.has(item.id)) return false;
        const other = item.proposed_patch && typeof item.proposed_patch === "object" ? item.proposed_patch as Record<string, unknown> : {};
        if (numberingConflict(patch, other) || historyTargetsOverlap(patch, other)) return true;
        if (patch.numbering_correction_id === item.id && matchingNumberingMember(
          other, linkedSource, questionTarget, questionSourceIndex,
        )) return false;
        const otherQuestionTarget = String(other.target_id ?? other.affected_id ?? "");
        // The anchor label is not a content target. A family may move a
        // page-five occurrence while a page-three amendment keeps that label.
        if (isFamily || other.operation === "rename_question_family") {
          return isFamily
            ? numberingMembers(patch).some(member => member.target_id === otherQuestionTarget)
            : numberingMembers(other).some(member => member.target_id === questionTarget);
        }
        const otherSourceIndex = other.source_block_index == null ? null : Number(other.source_block_index);
        const sameQuestionTarget = !["resolve_visual_evidence_association", "resolve_visual_mark_change"].includes(String(patch.operation ?? "")) &&
          other.operation !== "resolve_visual_evidence_association" &&
          questionTarget && otherQuestionTarget === questionTarget && (
          questionSourceIndex === null || otherSourceIndex === null || questionSourceIndex === otherSourceIndex
        );
        const sameTarget = sameQuestionTarget || target && stagedTarget(other) === target;
        const otherNumberingSource = other.operation === "rename_question_identifier"
          ? `${String(other.affected_id ?? other.source_id ?? "")}@${String(other.source_block_index ?? "")}` : "";
        const sameNumberingSource = numberingSource && otherNumberingSource === numberingSource;
        return Boolean(sameTarget || sameNumberingSource);
      });
      if (conflict) {
        return Response.json({ error: "conflicting_staged_correction", target }, { status: 409 });
      }
    }

    const now = new Date().toISOString();
    const { data: confirmedCorrection, error: confirmError } = await ctx.supabaseAdmin.from("corrections").update({
      confirmation_status: "confirmed", confirmed_at: now, updated_at: now,
    }).eq("id", correctionId).eq("confirmation_status", "pending")
      .select("id,job_id,exception_id,display_text,proposed_patch,confirmation_status,confirmed_at,applied_at")
      .maybeSingle();
    if (confirmError || !confirmedCorrection) {
      return Response.json({ error: "correction_confirmation_failed" }, { status: 409 });
    }

    await ctx.supabaseAdmin.from("exceptions").update(retainParentReview ? {
      status: "open", resolved_by_correction_id: null, updated_at: now,
    } : {
      status: "resolved", resolved_by_correction_id: correctionId, updated_at: now,
    }).eq("id", correction.exception_id).eq("status", "awaiting_confirmation");

    const visualMarkMembers = Array.isArray(patch.visual_mark_change_member_exception_ids)
      ? patch.visual_mark_change_member_exception_ids.map(String).filter((id) => UUID_RE.test(id)) : [];
    if (patch.visual_mark_change_review_unit_id && visualMarkMembers.length) {
      await ctx.supabaseAdmin.from("exceptions").update({
        status: "resolved", resolved_by_correction_id: correctionId, updated_at: now,
      }).eq("job_id", correction.job_id).in("id", visualMarkMembers)
        .in("status", ["open", "awaiting_reinterpretation", "awaiting_confirmation"]);
    }
    if (isFamily) {
      await ctx.supabaseAdmin.from("exceptions").update({
        status: "resolved", resolved_by_correction_id: correctionId, updated_at: now,
      }).eq("job_id", correction.job_id).in("id", familyIds).eq("status", "open");
    }

    const { count } = await ctx.supabaseAdmin.from("exceptions")
      .select("id", { count: "exact", head: true })
      .eq("job_id", correction.job_id)
      .in("status", ["open", "awaiting_reinterpretation", "awaiting_confirmation"]);
    const remaining = Number(count ?? 0);

    const { data: job, error: jobError } = await ctx.supabaseAdmin.from("jobs")
      .update({
        status: deferRevalidation ? "needs_review" : "correction_confirmed",
        stage: deferRevalidation ? "phase8_corrections_staged" : "phase7_correction_confirmed",
        review_required: deferRevalidation || remaining > 0, updated_at: now,
        error_code: null, error_message: null,
      })
      .eq("id", correction.job_id)
      .in("status", ["correction_pending", "needs_review"])
      .select("id,user_id,attempt_count").maybeSingle();
    if (jobError || !job) return Response.json({ error: "job_transition_failed" }, { status: 502 });

    await ctx.supabaseAdmin.from("job_events").insert({
      job_id: correction.job_id, user_id: correction.user_id,
      event_type: deferRevalidation ? "phase8_correction_staged" : "phase7_correction_confirmed",
      stage: deferRevalidation ? "phase8_corrections_staged" : "phase7_correction_confirmed",
      payload: {
        correction_id: correctionId, exception_id: correction.exception_id,
        remaining_review_count: remaining,
        parent_review_retained: retainParentReview,
      },
    });

    if (deferRevalidation) {
      return Response.json({
        ok: true, correction_id: correctionId, staged: true,
        correction: confirmedCorrection,
        remaining_review_count: remaining,
        job_status: "needs_review", job_stage: "phase8_corrections_staged",
      });
    }

    const dispatched = await dispatchJob(
      ctx, correction.job_id, correction.user_id, Number(job.attempt_count ?? 0)
    );
    if (!dispatched.ok) {
      return Response.json({
        error: dispatched.error, correction_id: correctionId,
        confirmed: true, job_status: "correction_confirmed",
      }, { status: dispatched.status });
    }

    return Response.json({
      ok: true, correction_id: correctionId,
      remaining_review_count: remaining,
      job_status: "dispatched", job_stage: "phase7_redispatch",
    }, { status: 202 });
  }),
};
