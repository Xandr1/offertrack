/** @jest-environment jsdom */

import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { ApiError, getCurrentUser, login, resendVerificationEmail } from "@/lib/api";
import { emitAuthEvent } from "@/lib/auth-coordinator";
import { queryKeys } from "@/lib/query-keys";
import { LoginClient } from "./login-client";

const mockPush = jest.fn();
const mockReplace = jest.fn();

jest.mock("next/navigation", () => ({
  useRouter: () => ({ push: mockPush, replace: mockReplace }),
  useSearchParams: () => new URLSearchParams(),
}));

jest.mock("@/lib/api", () => ({
  ...jest.requireActual("@/lib/api"),
  getCurrentUser: jest.fn(),
  login: jest.fn(),
  resendVerificationEmail: jest.fn(),
}));

const mockedGetCurrentUser = jest.mocked(getCurrentUser);

describe("LoginClient session verification", () => {
  beforeEach(() => {
    jest.clearAllMocks();
  });

  afterEach(() => {
    jest.useRealTimers();
    emitAuthEvent("signed-in");
  });

  it("uses the same server wait and resend cooldown for unverified sign-ins", async () => {
    emitAuthEvent("signed-out");
    jest.mocked(login).mockRejectedValue(new ApiError(403, '{"code":"EMAIL_NOT_VERIFIED"}'));
    const resend = jest.mocked(resendVerificationEmail)
      .mockRejectedValueOnce(new ApiError(429, "", "15"))
      .mockResolvedValue({ ok: true });
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(<QueryClientProvider client={client}><LoginClient /></QueryClientProvider>);
    const email = await screen.findByLabelText("Email");
    const button = (name: string) => screen.getByRole("button", { name }) as HTMLButtonElement;
    jest.useFakeTimers();
    fireEvent.change(email, { target: { value: "first@example.invalid" } });
    fireEvent.change(screen.getByLabelText("Password"), { target: { value: "test-password" } });
    await act(async () => { fireEvent.click(button("Sign in")); });
    await act(async () => { fireEvent.click(button("Resend verification email")); });
    expect(screen.getByRole("alert").textContent).toMatch(/Too many requests/);
    await act(async () => { fireEvent.click(button("Sign in")); });
    expect(screen.queryByText(/Too many requests/)).toBeNull();
    expect(button("Resend in 00:15").disabled).toBe(true);
    act(() => jest.advanceTimersByTime(15_000));
    await act(async () => { fireEvent.click(button("Resend verification email")); });
    expect(screen.getByRole("status").textContent).toBe("New link requested.");
    await act(async () => { fireEvent.click(button("Sign in")); });
    expect(screen.queryByRole("status")).toBeNull();
    expect(button("Resend in 02:00").disabled).toBe(true);
    expect(resend).toHaveBeenCalledTimes(2);
    expect(resend).toHaveBeenCalledWith({ email: "first@example.invalid" });
    fireEvent.change(email, { target: { value: "second@example.invalid" } });
    await act(async () => { fireEvent.click(button("Sign in")); });
    expect(screen.queryByRole("status")).toBeNull();
    expect(button("Resend verification email").disabled).toBe(false);

    resend.mockImplementationOnce(() => new Promise(resolve => setTimeout(() => resolve({ ok: true }), 500)));
    fireEvent.click(button("Resend verification email"));
    await act(async () => { fireEvent.click(button("Sign in")); });
    await act(async () => { jest.advanceTimersByTime(500); });
    expect(screen.queryByRole("status")).toBeNull();
    expect(button("Resend in 02:00").disabled).toBe(true);
  });

  it("does not redirect from stale auth after a fresh unauthorized response", async () => {
    mockedGetCurrentUser.mockRejectedValue(new ApiError(401, "Unauthorized"));
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    queryClient.setQueryData(queryKeys.authMe, {
      id: "stale-user",
      email: "stale@example.com",
      name: null,
    });
    queryClient.setQueryData(queryKeys.dashboardSummary, { stale: true });

    render(
      <QueryClientProvider client={queryClient}>
        <LoginClient />
      </QueryClientProvider>,
    );

    expect(await screen.findByRole("heading", { name: "Sign in" })).toBeTruthy();
    await waitFor(() => {
      expect(queryClient.getQueryData(queryKeys.authMe)).toBeUndefined();
    });
    expect(queryClient.getQueryData(queryKeys.dashboardSummary)).toBeUndefined();
    expect(mockReplace).not.toHaveBeenCalledWith("/dashboard");
    expect(mockPush).not.toHaveBeenCalledWith("/dashboard");
  });

  it("does not recheck the session when typing into the login form", async () => {
    mockedGetCurrentUser.mockRejectedValue(new ApiError(401, "Unauthorized"));
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });

    render(
      <QueryClientProvider client={queryClient}>
        <LoginClient />
      </QueryClientProvider>,
    );

    const emailInput = await screen.findByLabelText("Email");
    await waitFor(() => expect(mockedGetCurrentUser).toHaveBeenCalled());
    const sessionChecksBeforeTyping = mockedGetCurrentUser.mock.calls.length;
    await userEvent.type(emailInput, "person@example.com");

    expect(mockedGetCurrentUser).toHaveBeenCalledTimes(sessionChecksBeforeTyping);
  });
});
