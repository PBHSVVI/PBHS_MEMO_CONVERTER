import "jsr:@supabase/functions-js/edge-runtime.d.ts";
import { withSupabase } from "npm:@supabase/server@^1";

const PROFILE = "user_id,email,display_name,role,hod_scope,active,must_change_password";
const HOD_SCOPES = new Set(["mathematics", "mathematical_literacy", "fs_mathematics"]);
const BAND = /^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/i;
const SCHOOL_EMAIL = /^[a-z0-9._%+-]{1,64}@boyshigh\.com$/i;

function validPassword(s: unknown): s is string {
  return typeof s === "string" && s.length >= 12 && new TextEncoder().encode(s).length <= 72
    && /[a-z]/.test(s) && /[A-Z]/.test(s) && /\d/.test(s) && /[^a-zA-Z\d\s]/.test(s);
}

function failure(error: string, status = 400) {
  return Response.json({ error }, { status });
}

export default {
  fetch: withSupabase({ auth: "user" }, async (request, ctx) => {
    if (request.method !== "POST") return failure("method_not_allowed", 405);
    const { data: allowed, error: permissionError } = await ctx.supabase.rpc("pbhs_is_application_administrator");
    if (permissionError || allowed !== true) return failure("administration_unavailable", 403);
    const { data: identity, error: identityError } = await ctx.supabase.auth.getUser();
    if (identityError || !identity.user) return failure("authentication_required", 401);

    const body = await request.json().catch(() => null);
    if (!body || typeof body !== "object" || Array.isArray(body)) return failure("invalid_staff_request");
    const db = ctx.supabaseAdmin;
    const profiles = () => db.from("department_profiles");
    if (body.action === "list") {
      const { data, error } = await profiles().select(PROFILE).order("display_name");
      return error ? failure("staff_list_failed", 502) : Response.json({ staff: data });
    }

    const name = typeof body.display_name === "string" ? body.display_name.trim() : "";
    const email = typeof body.email === "string" ? body.email.trim().toLowerCase() : "";
    const scope = body.hod_scope;
    const role = body.role;
    if (body.action === "create" || body.action === "edit") {
      if (!name || name.length > 120 || !SCHOOL_EMAIL.test(email) ||
          !(role === "teacher" && scope === null || role === "hod" && HOD_SCOPES.has(scope))) {
        return failure("invalid_staff_details");
      }
    }
    if (body.action === "create") {
      if (!validPassword(body.password)) return failure("invalid_temporary_password");
      const { data, error } = await db.auth.admin.createUser({
        email, password: body.password, email_confirm: true,
      });
      if (error || !data.user) return failure("staff_identity_not_created", 409);
      const userId = data.user.id;
      const { error: insertError } = await profiles().insert({
        user_id: userId, display_name: name, email, role, hod_scope: scope,
        active: true, must_change_password: true,
      });
      if (insertError) {
        // A lost response can follow a successful insert. Only roll back the
        // identity created by this call, and only if its profile is absent.
        const { data: saved, error: lookupError } = await profiles().select("user_id").eq("user_id", userId).maybeSingle();
        if (lookupError) return failure("staff_creation_needs_check", 502);
        if (saved) return Response.json({ ok: true });
        const { error: cleanupError } = await db.auth.admin.deleteUser(userId);
        return failure(cleanupError ? "staff_creation_needs_check" : "staff_profile_not_created", 502);
      }
      return Response.json({ ok: true });
    }
    if (typeof body.user_id !== "string" || !BAND.test(body.user_id)) return failure("invalid_staff_account");
    const { data: target, error: targetError } = await profiles()
      .select(PROFILE + ",updated_at,password_reset_after").eq("user_id", body.user_id).maybeSingle();
    if (targetError) return failure("staff_lookup_failed", 502);
    if (!target) return failure("staff_not_found", 404);
    const self = identity.user.id === target.user_id;
    if (self && (body.action === "reset" || body.active === false ||
        (body.action === "edit" && email !== target.email))) return failure("administrator_access_protected", 409);

    if (body.action === "edit") {
      if (email !== target.email) {
        const { error } = await db.auth.admin.updateUserById(target.user_id, { email, email_confirm: true });
        if (error) return failure("staff_email_not_changed", 409);
      }
      const { error } = await profiles().update({ display_name: name, role, hod_scope: scope }).eq("user_id", target.user_id);
      return error ? failure("staff_details_not_saved", 502) : Response.json({ ok: true });
    }
    if (body.action === "set_active" && typeof body.active === "boolean") {
      const { error } = await profiles().update({ active: body.active }).eq("user_id", target.user_id);
      return error ? failure("staff_access_not_changed", 409) : Response.json({ ok: true });
    }
    if (body.action === "reset") {
      if (!validPassword(body.password)) return failure("invalid_temporary_password");
      if (target.password_reset_after === "infinity" && Date.now() - Date.parse(target.updated_at) < 90_000) {
        return failure("staff_reset_in_progress", 409);
      }
      // Until Auth finishes, the gate rejects every session, even a newly
      // refreshed one. Afterward only a new sign-in can change the password.
      const { data: pending, error: gateError } = await profiles()
        .update({ must_change_password: true, password_reset_after: "infinity" })
        .eq("user_id", target.user_id).eq("updated_at", target.updated_at).select("updated_at").maybeSingle();
      if (gateError || !pending) return failure("staff_reset_not_started", 409);
      const { error } = await db.auth.admin.updateUserById(target.user_id, { password: body.password });
      if (error) return failure("staff_reset_incomplete", 502);
      const { data: finished, error: finishError } = await db.rpc("pbhs_finish_staff_reset", {
        p_user_id: target.user_id, p_started_at: pending.updated_at,
      });
      return finishError || finished !== true ? failure("staff_reset_incomplete", 502) : Response.json({ ok: true });
    }
    return failure("invalid_staff_action");
  }),
};
