/** @jest-environment jsdom */
import { act, fireEvent, render, screen } from "@testing-library/react";
import { ApiError, NetworkError, register, resendVerificationEmail } from "@/lib/api";
import RegisterPage from "./page";

jest.mock("next/navigation", () => ({
  useRouter: () => ({ replace: jest.fn() }),
  useSearchParams: () => new URLSearchParams(location.search),
}));
jest.mock("@tanstack/react-query", () => ({ useQueryClient: jest.fn() }));
jest.mock("@/lib/auth-session-cache", () => ({ clearAuthSessionQueries: jest.fn() }));
jest.mock("@/lib/auth/use-fresh-auth-session", () => ({
  useFreshAuthSession: () => ({ status: "unauthenticated" }),
}));
jest.mock("@/lib/api", () => ({
  ...jest.requireActual("@/lib/api"),
  register: jest.fn(),
  resendVerificationEmail: jest.fn(),
}));

const start = jest.mocked(register);
const resend = jest.mocked(resendVerificationEmail);
const address = "new-user@example.invalid";

beforeEach(() => {
  jest.useFakeTimers();
  history.replaceState(null, "", "/register");
  start.mockReset().mockResolvedValue({ emailVerificationRequired: true });
  resend.mockReset().mockResolvedValue({ ok: true });
});

afterEach(() => { jest.useRealTimers(); });

const resendButton = (name = "Resend verification link") =>
  screen.getByRole("button", { name }) as HTMLButtonElement;

function expectConfirmation() {
  const email = screen.getByText(address, { selector: "strong" });
  expect(email.parentElement?.textContent).toBe(
    `Check your inbox at ${address} for a verification link. If you haven’t received it within 5 minutes, check your spam folder.`,
  );
}

const password = "  Ža!٢bc";

function signUp(value: string) {
  fireEvent.change(screen.getByLabelText("Email"), { target: { value: address } });
  fireEvent.change(screen.getByLabelText("Password"), { target: { value } });
  fireEvent.click(screen.getByRole("button", { name: "Sign up" }));
}

it("offers the existing Google flow and one email/password form, with resend only after signup", async () => {
  render(<RegisterPage />);
  expect(screen.getByText("Start with your job search tracker")).toBeTruthy();
  const google = screen.getByRole("link", { name: "Continue with Google" });
  expect(google.getAttribute("href")).toBe("http://localhost:8080/auth/oauth2/google/start");
  expect(google.querySelector("svg")).toBeTruthy();
  expect(screen.getByText("or sign up with your email")).toBeTruthy();
  expect(screen.queryByLabelText(/confirm|name/i)).toBeNull();
  expect(screen.queryByText("Resend verification link")).toBeNull();
  expect(screen.getByLabelText("Password").getAttribute("autocomplete")).toBe("new-password");
  const help = screen.getByText("Use a unique password with at least 8 characters, including at least 1 letter and 1 number");
  expect(screen.getByLabelText("Password").getAttribute("aria-describedby")).toBe(help.id);
  signUp(password);
  await screen.findByRole("heading", { name: "Check your email" });
  expect(start).toHaveBeenCalledWith({ email: address, password });
  expectConfirmation();
  expect(screen.getByRole("link", { name: "Sign in" }).getAttribute("href")).toBe("/login");

  expect(resendButton().disabled).toBe(false);
  let finish!: () => void;
  resend.mockImplementationOnce(() => new Promise(resolve => { finish = () => resolve({ ok: true }); }));
  const button = resendButton();
  fireEvent.click(button);
  fireEvent.click(button);
  fireEvent.submit(button.form!);
  expect(button.disabled).toBe(true);
  expect(resend).toHaveBeenCalledTimes(1);
  expect(resend).toHaveBeenCalledWith({ email: address });
  await act(async () => { finish(); });
  expect(screen.getByRole("status").textContent).toBe("New link requested.");
  expect(resendButton("Resend in 02:00").disabled).toBe(true);
  act(() => jest.advanceTimersByTime(1000));
  expect(resendButton("Resend in 01:59").disabled).toBe(true);
  fireEvent.submit(button.form!);
  expect(resend).toHaveBeenCalledTimes(1);
  act(() => {
    jest.setSystemTime(Date.now() + 119_000);
    document.dispatchEvent(new Event("visibilitychange"));
  });
  expect(resendButton().disabled).toBe(false);
  await act(async () => { fireEvent.click(resendButton()); });
  expect(resend).toHaveBeenCalledTimes(2);
  expect(resendButton("Resend in 02:00").disabled).toBe(true);
  fireEvent.click(screen.getByRole("button", { name: "Back to registration" }));
  expect((screen.getByLabelText("Password") as HTMLInputElement).value).toBe("");
  expect(start).toHaveBeenCalledTimes(1);
});

it.each([
  ["success", null, "Resend in 02:00"],
  ["rate limit", new ApiError(429, "", "61"), "Resend in 01:01"],
  ["network failure", new NetworkError(), "Resend verification link"],
] as const)("clears resend feedback after %s when registering again, keeping any cooldown", async (_, error, label) => {
  if (error) resend.mockRejectedValueOnce(error);
  render(<RegisterPage />);
  await act(async () => { signUp(password); });
  await act(async () => { fireEvent.click(resendButton()); });
  expect(screen.getByRole(error ? "alert" : "status")).toBeTruthy();

  fireEvent.click(screen.getByRole("button", { name: "Back to registration" }));
  await act(async () => { signUp(password); });
  expectConfirmation();
  expect(screen.queryByRole("status")).toBeNull();
  expect(screen.queryByRole("alert")).toBeNull();
  expect(resendButton(label).disabled).toBe(label.startsWith("Resend in "));
  expect(resend).toHaveBeenCalledTimes(1);
});

it("requests a replacement link with email alone and gives generic feedback", async () => {
  history.replaceState(null, "", "/register?resend=1");
  render(<RegisterPage />);
  expect(screen.getByRole("heading", { name: "Request a new verification link" })).toBeTruthy();
  expect(screen.queryByLabelText("Password")).toBeNull();
  expect(screen.queryByRole("link", { name: "Continue with Google" })).toBeNull();
  fireEvent.change(screen.getByLabelText("Email"), { target: { value: address } });
  await act(async () => { fireEvent.click(resendButton()); });
  expect(screen.getByRole("status").textContent).toBe("New link requested.");
  expectConfirmation();
  expect(resendButton("Resend in 02:00").disabled).toBe(true);
  fireEvent.click(screen.getByRole("button", { name: "Use a different email" }));
  fireEvent.change(screen.getByLabelText("Email"), { target: { value: "other@example.invalid" } });
  expect(resendButton().disabled).toBe(false);
  fireEvent.change(screen.getByLabelText("Email"), { target: { value: address.toUpperCase() } });
  expect(resendButton("Resend in 02:00").disabled).toBe(true);
  expect(resend).toHaveBeenCalledWith({ email: address });
  expect(start).not.toHaveBeenCalled();
});

it.each([
  ["137", "02:17", 137],
  ["Thu, 01 Jan 1970 00:01:07 GMT", "01:07", 67],
  ["invalid", "02:00", 120],
] as const)("respects Retry-After %s without duplicate form submissions", async (header, label, seconds) => {
  jest.setSystemTime(0);
  history.replaceState(null, "", "/register?resend=1");
  resend.mockRejectedValueOnce(new ApiError(429, "", header));
  const { unmount } = render(<RegisterPage />);
  fireEvent.change(screen.getByLabelText("Email"), { target: { value: address } });
  await act(async () => { fireEvent.click(resendButton()); });
  expect(screen.getByRole("alert").textContent).toMatch(/Too many requests/);
  const button = resendButton("Resend in " + label);
  expect(button.disabled).toBe(true);
  fireEvent.submit(button.form!);
  expect(resend).toHaveBeenCalledTimes(1);
  act(() => jest.advanceTimersByTime(seconds * 1000));
  expect(resendButton().disabled).toBe(false);
  await act(async () => { fireEvent.click(resendButton()); });
  expectConfirmation();
  expect(screen.queryByRole("alert")).toBeNull();
  act(() => jest.advanceTimersByTime(0));
  expect(jest.getTimerCount()).toBe(1);
  unmount();
  expect(jest.getTimerCount()).toBe(0);
});

it.each([new NetworkError(), new ApiError(503, "")])("allows immediate retry after %s", async error => {
  resend.mockRejectedValueOnce(error);
  render(<RegisterPage />);
  signUp(password);
  await screen.findByRole("heading", { name: "Check your email" });
  await act(async () => { fireEvent.click(resendButton()); });
  expect(screen.getByRole("alert")).toBeTruthy();
  expect(resendButton().disabled).toBe(false);
  await act(async () => { fireEvent.click(resendButton()); });
  expect(screen.queryByRole("alert")).toBeNull();
  expect(resendButton("Resend in 02:00").disabled).toBe(true);
});

it("rejects oversized passwords without truncation", () => {
  render(<RegisterPage />);
  signUp("a".repeat(64) + "1");
  expect(screen.getByRole("alert").textContent).toBe("Password is too long");
  expect(start).not.toHaveBeenCalled();
});
