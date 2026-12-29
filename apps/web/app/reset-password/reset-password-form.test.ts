/** @jest-environment jsdom */

import React from "react";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { clearCsrfToken } from "@/lib/api/client";
import { Providers } from "../providers";
import { emitAuthEvent } from "@/lib/auth-coordinator";
import { ResetPasswordClient } from "./reset-password-client";

jest.mock("next/navigation", () => ({ usePathname: () => location.pathname }));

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

  it("keeps reset success across a cross-tab sign-out through Providers", async () => {
    const fetchSpy = mockResetFetch();
    const user = userEvent.setup();

    render(React.createElement(Providers, null, React.createElement(ResetPasswordClient)));

    await user.type(await screen.findByLabelText("New password"), "new synthetic passphrase 8");
    await user.type(screen.getByLabelText("Confirm password"), "new synthetic passphrase 8");
    await user.click(screen.getByRole("button", { name: "Reset password" }));

    await waitFor(() => expect(fetchSpy).toHaveBeenCalledTimes(2));
    expect(fetchSpy.mock.calls[0][0]).toBe("http://localhost:8080/auth/csrf");
    expect(fetchSpy.mock.calls[1][0]).toBe(
      "http://localhost:8080/auth/password/reset",
    );
    expect((fetchSpy.mock.calls[1][1] as RequestInit).body).toBe(
      JSON.stringify({ token: resetToken, newPassword: "new synthetic passphrase 8" }),
    );
    expect(screen.getByText("Password reset")).toBeTruthy();
    await act(async () => { emitAuthEvent("signed-out"); });
    expect(location.hash).toBe("");
    expect(screen.queryByText("Reset link missing")).toBeNull();
    expect(screen.getByRole("heading", { name: "Password reset" })).toBeTruthy();
    expect(screen.getByRole("link", { name: "Sign in" }).getAttribute("href")).toBe("/login");
  });

  it("drops the unfinished form and link on sign-in but ignores a refresh", async () => {
    const fetchSpy = mockResetFetch();
    render(React.createElement(Providers, null, React.createElement(ResetPasswordClient)));
    const input = await screen.findByLabelText("New password");
    fireEvent.change(input, { target: { value: "private choice 1" } });
    act(() => emitAuthEvent("refreshed"));
    expect(screen.getByLabelText("New password")).toBe(input);
    act(() => emitAuthEvent("signed-in"));
    expect(screen.getByRole("heading", { name: "Reset link missing" })).toBeTruthy();
    expect(screen.queryByLabelText("New password")).toBeNull();
    expect(location.hash).toBe("");
    expect(fetchSpy).not.toHaveBeenCalled();
  });

  it.each([true, false])("clears the form during revocation and keeps only success (ok=%s)", async ok => {
    let finish!: (response: Response) => void;
    const fetchSpy = mockResetFetch(new Promise<Response>(resolve => { finish = resolve; }));
    render(React.createElement(Providers, null, React.createElement(ResetPasswordClient)));
    const password = "new synthetic passphrase 8";
    fireEvent.change(await screen.findByLabelText("New password"), { target: { value: password } });
    fireEvent.change(screen.getByLabelText("Confirm password"), { target: { value: password } });
    fireEvent.click(screen.getByRole("button", { name: "Reset password" }));
    await waitFor(() => expect(fetchSpy).toHaveBeenCalledTimes(2));
    act(() => emitAuthEvent("signed-out"));
    expect(screen.queryByLabelText("New password")).toBeNull();
    expect(screen.getByRole("status").textContent).toContain("Resetting");
    await act(async () => finish({
      ok, status: ok ? 200 : 400, text: async () => JSON.stringify(ok ? { ok } : { code: "INVALID_AUTH_TOKEN" }),
    } as Response));
    expect(screen.getByRole("heading", { name: ok ? "Password reset" : "Reset link missing" })).toBeTruthy();
    expect(screen.queryByLabelText("New password")).toBeNull();
    expect(fetchSpy).toHaveBeenCalledTimes(2);
  });

  it("preserves Unicode and spaces and lets the server reject a predictable password", async () => {
    const message = "Choose a less common password";
    const fetchSpy = jest.fn()
      .mockResolvedValueOnce({ ok: true, status: 200, text: async () =>
        JSON.stringify({ token: "masked-token", headerName: "X-XSRF-TOKEN" }) })
      .mockResolvedValueOnce({ ok: false, status: 400, text: async () =>
        JSON.stringify({ code: "VALIDATION_ERROR", fieldErrors: [{ field: "newPassword", message }] }) })
      .mockResolvedValueOnce({ ok: true, status: 200, text: async () => JSON.stringify({ ok: true }) });
    global.fetch = fetchSpy as unknown as typeof fetch;
    render(React.createElement(ResetPasswordClient));
    const input = await screen.findByLabelText("New password");
    const confirmation = screen.getByLabelText("Confirm password");
    const submit = screen.getByRole("button", { name: "Reset password" });
    fireEvent.change(input, { target: { value: "offertrack123456" } });
    fireEvent.change(confirmation, { target: { value: "offertrack123456" } });
    fireEvent.click(submit);
    expect((await screen.findByRole("alert")).textContent).toBe(message);
    const valid = " a1" + "😀".repeat(15) + " ";
    fireEvent.change(input, { target: { value: valid } });
    fireEvent.change(confirmation, { target: { value: valid } });
    fireEvent.click(submit);
    await screen.findByRole("heading", { name: "Password reset" });
    expect(JSON.parse(fetchSpy.mock.calls[2][1].body).newPassword === valid).toBe(true);
  });

  it("uses a replacement fragment with empty fields and waits for submission", async () => {
    const fetchSpy = mockResetFetch();
    const user = userEvent.setup();
    const newToken = "s".repeat(43);
    render(React.createElement(ResetPasswordClient));
    await user.type(await screen.findByLabelText("New password"), "old synthetic passphrase 9");
    await user.type(screen.getByLabelText("Confirm password"), "old synthetic passphrase 9");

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

    await user.type(screen.getByLabelText("New password"), "new synthetic passphrase 8");
    await user.type(screen.getByLabelText("Confirm password"), "new synthetic passphrase 8");
    await user.click(screen.getByRole("button", { name: "Reset password" }));
    await screen.findByRole("heading", { name: "Password reset" });
    expect(fetchSpy).toHaveBeenCalledTimes(2);
    expect((fetchSpy.mock.calls[1][1] as RequestInit).body ===
      JSON.stringify({ token: newToken, newPassword: "new synthetic passphrase 8" })).toBe(true);
  });
});

const mockResetFetch = (resetResponse: Response | Promise<Response> = {
  ok: true, status: 200, text: async () => JSON.stringify({ ok: true }),
} as Response) => {
  const fetchMock = jest
    .fn()
    .mockResolvedValueOnce({
      ok: true,
      status: 200,
      text: async () =>
        JSON.stringify({ token: "masked-token", headerName: "X-XSRF-TOKEN" }),
    } as Response)
    .mockResolvedValueOnce(resetResponse);

  global.fetch = fetchMock as unknown as typeof fetch;
  return fetchMock;
};
