/** @jest-environment jsdom */
import React, { StrictMode } from "react";
import { act, fireEvent, render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { VerifyEmailClient } from "./verify-email-client";
import { Providers } from "../providers";
import { emitAuthEvent } from "@/lib/auth-coordinator";
import { ApiError, NetworkError, confirmEmail, verifyEmail } from "@/lib/api";

jest.mock("next/navigation", () => ({ usePathname: () => location.pathname }));
jest.mock("@/lib/api", () => ({
  ...jest.requireActual("@/lib/api"), confirmEmail: jest.fn(), verifyEmail: jest.fn(),
}));
const confirm = jest.mocked(confirmEmail);
const verify = jest.mocked(verifyEmail);

function choosePassword() {
  fireEvent.click(screen.getByRole("button", { name: "Set a different password" }));
}
const token = "a".repeat(43);
const nextToken = "b".repeat(43);

async function changeFragment(fragment: string) {
  await act(async () => {
    const changed = new Promise<void>(resolve => {
      window.addEventListener("hashchange", () => resolve(), { once: true });
    });
    window.location.hash = fragment;
    await changed;
  });
  expect(window.location.hash === "").toBe(true);
}

function enterCredentials(password: string, confirmation: string, name: string) {
  fireEvent.change(screen.getByLabelText("New password"), { target: { value: password } });
  fireEvent.change(screen.getByLabelText("Confirm password"), { target: { value: confirmation } });
  fireEvent.change(screen.getByLabelText("Name (optional)"), { target: { value: name } });
}

function expectEmptyForm() {
  for (const label of ["New password", "Confirm password", "Name (optional)"]) {
    expect((screen.getByLabelText(label) as HTMLInputElement).value === "").toBe(true);
  }
  expect(screen.queryByRole("alert")).toBeNull();
}

beforeEach(() => { verify.mockReset(); confirm.mockReset(); });

it("confirms explicitly without re-entering a password and survives unrelated auth events", async () => {
  history.replaceState(null, "", "/verify-email#token=" + token);
  confirm.mockResolvedValue({ verified: true });
  render(<StrictMode><Providers><VerifyEmailClient /></Providers></StrictMode>);
  const submit = await screen.findByRole("button", { name: "Confirm email" });
  expect(location.hash).toBe("");
  expect(confirm).not.toHaveBeenCalled();
  expect(screen.queryByLabelText("New password")).toBeNull();
  fireEvent.click(submit);
  await screen.findByRole("heading", { name: "Email verified" });
  await act(async () => { emitAuthEvent("signed-out"); emitAuthEvent("signed-in"); });
  expect(screen.getByRole("heading", { name: "Email verified" })).toBeTruthy();
  expect(screen.getByRole("link", { name: "Sign in" }).getAttribute("href")).toBe("/login");
  expect(confirm).toHaveBeenCalledTimes(1);
  expect(confirm.mock.calls[0][0] === token).toBe(true);
  expect(verify).not.toHaveBeenCalled();
});

it("discards the unfinished password, name and link on account change", async () => {
  history.replaceState(null, "", "/verify-email#token=" + token);
  render(<Providers><VerifyEmailClient /></Providers>);
  await screen.findByRole("heading", { name: "Confirm your email" });
  choosePassword();
  enterCredentials("private choice 1", "private choice 1", "Private name");
  act(() => emitAuthEvent("signed-out"));
  expect(screen.getByRole("heading", { name: "Verification link missing" })).toBeTruthy();
  expect(screen.queryByLabelText("New password")).toBeNull();
  expect(screen.queryByLabelText("Name (optional)")).toBeNull();
  await changeFragment("token=" + nextToken);
  choosePassword();
  expectEmptyForm();
  expect(verify).not.toHaveBeenCalled();
});

it.each([true, false])("keeps only successful confirmation across a sign-in (verified=%s)", async verified => {
  history.replaceState(null, "", "/verify-email#token=" + token);
  let finish!: (result: { verified: boolean }) => void;
  confirm.mockImplementationOnce(() => new Promise(resolve => { finish = resolve; }));
  render(<Providers><VerifyEmailClient /></Providers>);
  fireEvent.click(await screen.findByRole("button", { name: "Confirm email" }));
  act(() => emitAuthEvent("signed-in"));
  expect(screen.queryByRole("button", { name: "Confirm email" })).toBeNull();
  expect(screen.getByRole("status").textContent).toContain("Verifying");
  await act(async () => finish({ verified }));
  expect(screen.getByRole("heading", { name: verified ? "Email verified" : "Verification link missing" })).toBeTruthy();
  expect(screen.queryByLabelText("New password")).toBeNull();
  expect(confirm).toHaveBeenCalledTimes(1);
});

it("offers email-only resend after an expired confirmation", async () => {
  history.replaceState(null, "", "/verify-email#token=" + token);
  confirm.mockRejectedValueOnce(new ApiError(400, JSON.stringify({ code: "INVALID_AUTH_TOKEN" })));
  render(<VerifyEmailClient />);
  fireEvent.click(await screen.findByRole("button", { name: "Confirm email" }));
  expect((await screen.findByRole("alert")).textContent).toBe("Link is invalid or expired.");
  expect(screen.getByRole("link", { name: "Request a new verification link" }).getAttribute("href")).toBe("/register?resend=1");
});

it("lets the owner replace the password when browser proof is missing", async () => {
  history.replaceState(null, "", "/verify-email#token=" + token);
  confirm.mockResolvedValue({ verified: false });
  verify.mockResolvedValue({ verified: true });
  render(<VerifyEmailClient />);
  fireEvent.click(await screen.findByRole("button", { name: "Confirm email" }));
  await screen.findByRole("heading", { name: "Set your password" });
  expectEmptyForm();
  enterCredentials("New choice 8", "New choice 8", "");
  fireEvent.click(screen.getByRole("button", { name: "Verify email and set password" }));
  await screen.findByRole("heading", { name: "Email verified" });
  expect(verify.mock.calls[0][0].token === token).toBe(true);
});

it("clears the fragment and requires an explicit submit under effect replay", async () => {
  history.replaceState(null, "", "/verify-email#token=" + token);
  let finish!: (result: { verified: boolean }) => void;
  verify.mockImplementation(() => new Promise(resolve => { finish = resolve; }));
  render(<StrictMode><VerifyEmailClient /></StrictMode>);
  await screen.findByRole("heading", { name: "Confirm your email" });
  choosePassword();
  expect(location.hash).toBe("");
  expect(verify).not.toHaveBeenCalled();
  expect(document.body.textContent).not.toContain(token);

  fireEvent.change(screen.getByLabelText("New password"), { target: { value: "valid synthetic passphrase 8" } });
  fireEvent.change(screen.getByLabelText("Confirm password"), { target: { value: "valid synthetic passphrase 8" } });
  fireEvent.change(screen.getByLabelText("Name (optional)"), { target: { value: "New User" } });
  const form = screen.getByRole("button", { name: "Verify email and set password" }).closest("form")!;
  fireEvent.submit(form);
  fireEvent.submit(form);
  expect(verify).toHaveBeenCalledTimes(1);
  expect(verify).toHaveBeenCalledWith({ token, newPassword: "valid synthetic passphrase 8", name: "New User" });
  await act(async () => finish({ verified: true }));
  expect(screen.getByRole("heading", { name: "Email verified" })).toBeTruthy();
  expect(screen.getByRole("link", { name: "Sign in" }).getAttribute("href")).toBe("/login");
});

it("loses the in-memory token when the page loads again without a fragment", async () => {
  history.replaceState(null, "", "/verify-email#token=" + token);
  const first = render(<VerifyEmailClient />);
  await screen.findByRole("heading", { name: "Confirm your email" });
  choosePassword();
  first.unmount();
  render(<VerifyEmailClient />);
  await screen.findByRole("heading", { name: "Verification link missing" });
  expect(verify).not.toHaveBeenCalled();
});

it("checks confirmation and allows another submit after a network error", async () => {
  history.replaceState(null, "", "/verify-email#token=" + token);
  verify.mockRejectedValueOnce(new NetworkError()).mockResolvedValueOnce({ verified: true });
  render(<VerifyEmailClient />);
  await screen.findByRole("heading", { name: "Confirm your email" });
  choosePassword();
  fireEvent.change(screen.getByLabelText("New password"), { target: { value: "valid synthetic passphrase 8" } });
  fireEvent.change(screen.getByLabelText("Confirm password"), { target: { value: "Different1" } });
  const submit = screen.getByRole("button", { name: "Verify email and set password" });
  fireEvent.click(submit);
  expect(screen.getByRole("alert").textContent).toBe("Passwords must match.");
  expect(verify).not.toHaveBeenCalled();

  fireEvent.change(screen.getByLabelText("Confirm password"), { target: { value: "valid synthetic passphrase 8" } });
  fireEvent.click(submit);
  expect((await screen.findByRole("alert")).textContent).toMatch(/connect to the server/i);
  fireEvent.click(submit);
  await screen.findByRole("heading", { name: "Email verified" });
  expect(verify).toHaveBeenCalledTimes(2);
});

it("preserves Unicode and spaces while showing server password feedback", async () => {
  history.replaceState(null, "", "/verify-email#token=" + token);
  const message = "Choose a less common password";
  verify.mockRejectedValueOnce(new ApiError(400, JSON.stringify({
    code: "VALIDATION_ERROR", fieldErrors: [{ field: "newPassword", message }],
  }))).mockResolvedValueOnce({ verified: true });
  render(<VerifyEmailClient />);
  await screen.findByRole("heading", { name: "Confirm your email" });
  choosePassword();
  const short = "OfferTrack123456";
  enterCredentials(short, short, "");
  const submit = screen.getByRole("button", { name: "Verify email and set password" });
  fireEvent.click(submit);
  expect((await screen.findByRole("alert")).textContent).toBe(message);
  const valid = " a8" + "😀".repeat(15) + " ";
  enterCredentials(valid, valid, "");
  fireEvent.click(submit);
  await screen.findByRole("heading", { name: "Email verified" });
  expect(verify.mock.calls[0][0].newPassword === short).toBe(true);
  expect(verify.mock.calls[1][0].newPassword === valid).toBe(true);
});

it("rejects old query-format links without submitting their tokens", async () => {
  history.replaceState(null, "", "/verify-email?token=" + token);
  render(<VerifyEmailClient />);
  await screen.findByText("Verification link missing");
  expect(screen.getByRole("link", { name: "Request a new verification link" }).getAttribute("href")).toBe("/register?resend=1");
  expect(verify).not.toHaveBeenCalled();
});
it("keeps the initial parsing state separate from a missing link", async () => {
  history.replaceState(null, "", "/verify-email");
  render(<VerifyEmailClient />);
  expect(screen.getByText("Opening verification link")).toBeTruthy();
  await screen.findByText("Verification link missing");
});

it("opens a new link on the mounted page and clears the previous link's form and success", async () => {
  history.replaceState(null, "", "/verify-email");
  verify.mockResolvedValue({ verified: true });
  const queryClient = new QueryClient();
  render(
    <StrictMode>
      <QueryClientProvider client={queryClient}><VerifyEmailClient /></QueryClientProvider>
    </StrictMode>,
  );
  await screen.findByRole("heading", { name: "Verification link missing" });
  await changeFragment("token=" + token);
  choosePassword();
  enterCredentials("old synthetic passphrase 9", "Mismatch1", "Old Name");
  fireEvent.click(screen.getByRole("button", { name: "Verify email and set password" }));
  expect(screen.getByRole("alert")).toBeTruthy();

  await changeFragment("token=" + nextToken);
  choosePassword();
  expectEmptyForm();
  expect(verify).not.toHaveBeenCalled();
  enterCredentials("new synthetic passphrase 8", "new synthetic passphrase 8", "New Name");
  fireEvent.click(screen.getByRole("button", { name: "Verify email and set password" }));
  await screen.findByRole("heading", { name: "Email verified" });
  expect(verify).toHaveBeenCalledTimes(1);
  const submitted = verify.mock.calls[0][0];
  expect(submitted.token === nextToken && submitted.newPassword === "new synthetic passphrase 8" &&
    submitted.name === "New Name").toBe(true);

  await changeFragment("token=" + token);
  choosePassword();
  expectEmptyForm();
  expect(verify).toHaveBeenCalledTimes(1);
  const observed = [location.href, JSON.stringify(localStorage), JSON.stringify(sessionStorage),
    JSON.stringify(queryClient.getQueryCache().getAll().map(query => query.queryKey))];
  const values = [token, nextToken, "old synthetic passphrase 9", "new synthetic passphrase 8", "Old Name", "New Name"];
  expect(observed.every(value => !values.some(secret => value.includes(secret)))).toBe(true);
});

it.each(["token=malformed", "token=" + token + "&token=" + nextToken])(
  "discards the previous link after an invalid replacement (%#)",
  async (replacement) => {
    history.replaceState(null, "", "/verify-email#token=" + token);
    render(<VerifyEmailClient />);
    await screen.findByRole("heading", { name: "Confirm your email" });
    choosePassword();
    enterCredentials("old synthetic passphrase 9", "old synthetic passphrase 9", "Old Name");
    const oldForm = screen.getByRole("button", { name: "Verify email and set password" }).closest("form")!;

    await act(async () => {
      const changed = new Promise<void>(resolve => {
        window.addEventListener("hashchange", () => resolve(), { once: true });
      });
      window.location.hash = replacement;
      // The old form can receive a submit before the browser delivers hashchange.
      fireEvent.submit(oldForm);
      await changed;
    });
    await screen.findByRole("heading", { name: "Verification link missing" });
    expect(window.location.hash === "").toBe(true);
    expect(verify).not.toHaveBeenCalled();
  },
);

it.each(["success", "failure"])("ignores a late %s from a previous link", async (outcome) => {
  history.replaceState(null, "", "/verify-email#token=" + token);
  let resolveFirst!: (result: { verified: boolean }) => void;
  let rejectFirst!: (error: Error) => void;
  verify.mockImplementationOnce(() => new Promise((resolve, reject) => {
    resolveFirst = resolve;
    rejectFirst = reject;
  })).mockResolvedValueOnce({ verified: true });
  render(<VerifyEmailClient />);
  await screen.findByRole("heading", { name: "Confirm your email" });
  choosePassword();
  enterCredentials("old synthetic passphrase 9", "old synthetic passphrase 9", "Old Name");
  fireEvent.click(screen.getByRole("button", { name: "Verify email and set password" }));
  expect(verify).toHaveBeenCalledTimes(1);

  await changeFragment("token=" + nextToken);
  choosePassword();
  expectEmptyForm();
  enterCredentials("new synthetic passphrase 8", "new synthetic passphrase 8", "New Name");
  await act(async () => {
    if (outcome === "success") resolveFirst({ verified: true });
    else rejectFirst(new NetworkError());
  });
  expect(screen.queryByRole("heading", { name: "Email verified" })).toBeNull();
  expect(screen.queryByRole("alert")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Verify email and set password" }));
  await screen.findByRole("heading", { name: "Email verified" });
  expect(verify).toHaveBeenCalledTimes(2);
  const submitted = verify.mock.calls[1][0];
  expect(submitted.token === nextToken && submitted.newPassword === "new synthetic passphrase 8" &&
    submitted.name === "New Name").toBe(true);
});
