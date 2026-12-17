/** @jest-environment jsdom */

import React from "react";
import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { clearCsrfToken } from "@/lib/api/client";
import { ResetPasswordClient } from "./reset-password-client";

const resetToken = "r".repeat(43);

describe("ResetPasswordForm", () => {
  beforeEach(() => {
    clearCsrfToken();
    history.replaceState(null, "", "/reset-password#token=" + resetToken);
  });

  afterEach(() => {
    delete (global as { fetch?: typeof fetch }).fetch;
    jest.restoreAllMocks();
  });

  it("validates matching passwords before submitting", async () => {
    const fetchSpy = jest.fn();
    global.fetch = fetchSpy as unknown as typeof fetch;
    const user = userEvent.setup();

    render(React.createElement(ResetPasswordClient));

    await user.type(await screen.findByLabelText("New password"), "Password1");
    await user.type(screen.getByLabelText("Confirm password"), "Password2");
    await user.click(screen.getByRole("button", { name: "Reset password" }));

    expect(screen.getByText("Passwords do not match.")).toBeTruthy();
    expect(fetchSpy).not.toHaveBeenCalled();
  });

  it("submits a valid reset token and renders the success state", async () => {
    const fetchSpy = mockOkFetch();
    const user = userEvent.setup();

    render(React.createElement(ResetPasswordClient));

    await user.type(await screen.findByLabelText("New password"), "NewPassword1");
    await user.type(screen.getByLabelText("Confirm password"), "NewPassword1");
    await user.click(screen.getByRole("button", { name: "Reset password" }));

    await waitFor(() => expect(fetchSpy).toHaveBeenCalledTimes(2));
    expect(fetchSpy.mock.calls[0][0]).toBe("http://localhost:8080/auth/csrf");
    expect(fetchSpy.mock.calls[1][0]).toBe(
      "http://localhost:8080/auth/password/reset",
    );
    expect((fetchSpy.mock.calls[1][1] as RequestInit).body).toBe(
      JSON.stringify({ token: resetToken, newPassword: "NewPassword1" }),
    );
    expect(screen.getByText("Password reset")).toBeTruthy();
    expect(screen.getByRole("link", { name: "Sign in" })).toBeTruthy();
  });

  it("uses a replacement fragment with empty fields and waits for submission", async () => {
    const fetchSpy = mockOkFetch();
    const user = userEvent.setup();
    const newToken = "s".repeat(43);
    render(React.createElement(ResetPasswordClient));
    await user.type(await screen.findByLabelText("New password"), "OldPassword1");
    await user.type(screen.getByLabelText("Confirm password"), "OldPassword1");

    await act(async () => {
      const changed = new Promise<void>(resolve => {
        window.addEventListener("hashchange", () => resolve(), { once: true });
      });
      window.location.hash = "token=" + newToken;
      await changed;
    });
    expect(location.hash === "").toBe(true);
    expect((screen.getByLabelText("New password") as HTMLInputElement).value === "").toBe(true);
    expect((screen.getByLabelText("Confirm password") as HTMLInputElement).value === "").toBe(true);
    expect(fetchSpy).not.toHaveBeenCalled();

    await user.type(screen.getByLabelText("New password"), "NewPassword1");
    await user.type(screen.getByLabelText("Confirm password"), "NewPassword1");
    await user.click(screen.getByRole("button", { name: "Reset password" }));
    await screen.findByRole("heading", { name: "Password reset" });
    expect(fetchSpy).toHaveBeenCalledTimes(2);
    expect((fetchSpy.mock.calls[1][1] as RequestInit).body ===
      JSON.stringify({ token: newToken, newPassword: "NewPassword1" })).toBe(true);
  });
});

const mockOkFetch = () => {
  const fetchMock = jest
    .fn()
    .mockResolvedValueOnce({
      ok: true,
      status: 200,
      text: async () =>
        JSON.stringify({ token: "masked-token", headerName: "X-XSRF-TOKEN" }),
    } as Response)
    .mockResolvedValueOnce({
      ok: true,
      status: 200,
      text: async () => JSON.stringify({ ok: true }),
    } as Response);

  global.fetch = fetchMock as unknown as typeof fetch;
  return fetchMock;
};
