import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { Administration } from "./Administration";

const administrator = {
  user_id: "admin", display_name: "Administrator", email: "admin@boyshigh.com",
  role: "teacher", hod_scope: null, active: true, must_change_password: false,
};
const staffMember = {
  ...administrator, user_id: "new-staff", display_name: "New teacher",
  email: "teacher@boyshigh.com", must_change_password: true,
};

describe("Administration", () => {
  it("shows onboarding state and protects the signed-in administrator from self-reset and deactivation", async () => {
    const client = { functions: { invoke: vi.fn().mockResolvedValue({ data: { staff: [administrator, staffMember] } }) } };
    render(<Administration client={client} user={{ id: administrator.user_id }} onBack={vi.fn()} />);
    const adminRow = (await screen.findByText(administrator.email)).closest("tr");
    expect(within(adminRow).queryByRole("button", { name: "Deactivate" })).toBeNull();
    expect(within(adminRow).queryByRole("button", { name: "Reset password" })).toBeNull();
    const staffRow = screen.getByText(staffMember.email).closest("tr");
    expect(within(staffRow).getByText("Password change required")).toBeTruthy();
    expect(within(staffRow).getByRole("button", { name: "Reset password" })).toBeTruthy();
  });

  it("creates a scoped HOD through the server and clears the temporary password", async () => {
    const invoke = vi.fn().mockResolvedValue({ data: { staff: [] } });
    render(<Administration client={{ functions: { invoke } }} user={{ id: administrator.user_id }} onBack={vi.fn()} />);
    await screen.findByRole("table");
    fireEvent.click(screen.getByRole("button", { name: "Create account" }));
    fireEvent.change(screen.getByLabelText("Full name"), { target: { value: "Disposable HOD" } });
    fireEvent.change(screen.getByLabelText("School email"), { target: { value: "hod@boyshigh.com" } });
    fireEvent.change(screen.getByLabelText("Departmental role"), { target: { value: "mathematical_literacy" } });
    fireEvent.click(screen.getByRole("button", { name: "Generate password" }));
    const password = screen.getByLabelText("Temporary password").value;
    expect(password).toHaveLength(24);
    fireEvent.click(screen.getByRole("button", { name: "Save account" }));
    await waitFor(() => expect(screen.queryByLabelText("Temporary password")).toBeNull());
    expect(invoke).toHaveBeenCalledWith("manage-staff", { body: {
      action: "create", user_id: undefined, display_name: "Disposable HOD", email: "hod@boyshigh.com",
      role: "hod", hod_scope: "mathematical_literacy", password,
    } });
    expect(screen.queryByText(password)).toBeNull();
  });
});
