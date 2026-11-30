import { useCallback, useEffect, useState } from "react";

const ROLES = {
  teacher: "Teacher",
  mathematics: "Mathematics HOD",
  mathematical_literacy: "Mathematical Literacy HOD",
  fs_mathematics: "Further Studies Mathematics HOD",
};
const roleValue = (profile) => profile.hod_scope || "teacher";

function temporaryPassword() {
  const alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_";
  const characters = crypto.getRandomValues(new Uint8Array(20));
  return "Az7!" + Array.from(characters, (value) => alphabet[value & 63]).join("");
}

export function Administration({ client, user, onBack }) {
  const [staff, setStaff] = useState(null);
  const [editor, setEditor] = useState(null);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState(null);
  const [password, setPassword] = useState("");
  const invoke = useCallback(async (body) => {
    const { data, error } = await client.functions.invoke("manage-staff", { body });
    if (error || !data) throw new Error("Staff request failed");
    return data;
  }, [client]);
  const load = useCallback(async () => {
    try {
      const { staff: profiles } = await invoke({ action: "list" });
      setStaff(profiles);
    } catch {
      setStaff([]);
      setMessage({ error: true, text: "The staff list could not be loaded. Close Administration and try again." });
    }
  }, [invoke]);
  useEffect(() => { void load(); }, [load]);

  function open(action, profile) {
    setPassword("");
    setMessage(null);
    setEditor({ action, profile });
  }

  async function save(event) {
    event.preventDefault();
    const { action, profile } = editor;
    const fields = new FormData(event.currentTarget);
    const body = { action, user_id: profile?.user_id };
    if (action === "create" || action === "edit") {
      const role = fields.get("role");
      Object.assign(body, {
        email: fields.get("email"), display_name: fields.get("display_name"),
        role: role === "teacher" ? "teacher" : "hod", hod_scope: role === "teacher" ? null : role,
      });
    }
    if (action === "create" || action === "reset") body.password = password;
    if (action === "set_active") body.active = !profile.active;
    setBusy(true);
    setMessage(null);
    try {
      await invoke(body);
      setEditor(null);
      setPassword("");
      setMessage({ error: false, text: "Staff account updated." });
      await load();
    } catch {
      setMessage({ error: true, text: "The change could not be confirmed. Check the staff list before retrying." });
      await load();
    } finally {
      setBusy(false);
    }
  }

  const profile = editor?.profile;
  const titles = { create: "Create account", edit: "Edit account", reset: "Reset temporary password", set_active: profile?.active ? "Deactivate account" : "Activate account" };
  return (
    <main className="workspace">
      <section className="panel">
        <button className="button quiet" type="button" onClick={onBack}>Back to workspace</button>
        <h1>Administration</h1>
        <button className="button primary" type="button" disabled={busy} onClick={() => open("create")}>Create account</button>
        {message && <p className={message.error ? "notice danger" : "notice"} role={message.error ? "alert" : "status"}>{message.text}</p>}
        {editor && (
          <form className="panel staff-account-form" onSubmit={save}>
            <h2>{titles[editor.action]}</h2>
            {profile && <p>{profile.display_name}</p>}
            {(editor.action === "create" || editor.action === "edit") && (
              <>
                <label>Full name<input name="display_name" required maxLength={120} defaultValue={profile?.display_name} /></label>
                <label>School email<input type="email" name="email" required readOnly={profile?.user_id === user.id} defaultValue={profile?.email} /></label>
                <label>Departmental role
                  <select name="role" defaultValue={profile ? roleValue(profile) : "teacher"}>
                    {Object.entries(ROLES).map(([role, label]) => <option key={role} value={role}>{label}</option>)}
                  </select>
                </label>
              </>
            )}
            {(editor.action === "create" || editor.action === "reset") && (
              <>
                <label>Temporary password
                  <input type="text" autoComplete="off" spellCheck={false} value={password}
                    onChange={(event) => setPassword(event.target.value)} minLength={12} required />
                </label>
                <button className="button secondary" type="button" onClick={() => setPassword(temporaryPassword())}>Generate password</button>
                <p>Use at least 12 characters with uppercase, lowercase, a number and a symbol. Share it privately. Staff must change it at first sign-in.</p>
              </>
            )}
            {editor.action === "set_active" && profile.active && <p>This will block sign-in to the workspace. Saved memoranda will be kept.</p>}
            <div className="staff-actions">
              <button className="button primary" disabled={busy}>{editor.action === "set_active" ? titles[editor.action] : "Save account"}</button>
              <button type="button" className="button secondary" disabled={busy} onClick={() => { setEditor(null); setPassword(""); }}>Cancel</button>
            </div>
          </form>
        )}
        {staff ? <div className="staff-table">
          <table>
            <thead><tr><th>Staff member</th><th>Role</th><th>Access</th><th>First login</th><th>Actions</th></tr></thead>
            <tbody>{staff.map((person) => (
              <tr key={person.user_id}>
                <td><strong>{person.display_name}</strong><br />{person.email}</td>
                <td>{ROLES[roleValue(person)]}</td>
                <td>{person.active ? "Active" : "Inactive"}</td>
                <td>{person.must_change_password ? "Password change required" : "Complete"}</td>
                <td><div className="staff-actions">
                  <button className="button secondary" disabled={busy} onClick={() => open("edit", person)}>Edit</button>
                  {person.user_id !== user.id && <>
                    <button className="button secondary" disabled={busy} onClick={() => open("reset", person)}>Reset password</button>
                    <button className="button secondary" disabled={busy} onClick={() => open("set_active", person)}>{person.active ? "Deactivate" : "Activate"}</button>
                  </>}
                </div></td>
              </tr>
            ))}</tbody>
          </table>
        </div> : <p>Loading staff accounts…</p>}
      </section>
    </main>
  );
}
