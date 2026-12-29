/** @jest-environment jsdom */
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { register, resendVerificationEmail } from "@/lib/api";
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
  history.replaceState(null, "", "/register");
  start.mockReset().mockResolvedValue({ emailVerificationRequired: true });
  resend.mockReset().mockResolvedValue({ ok: true });
});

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
  expect(screen.getByText(/^If .* needs verification/)).toBeTruthy();
  expect(screen.getByRole("link", { name: "Sign in" }).getAttribute("href")).toBe("/login");

  fireEvent.click(screen.getByRole("button", { name: "Resend verification link" }));
  await waitFor(() => {
    expect(resend).toHaveBeenCalledWith({ email: address });
    expect(screen.getByRole("button", { name: "Resend verification link" })).toBeTruthy();
  });
  expect(screen.getByRole("status").textContent).toContain("New link requested");
  fireEvent.click(screen.getByRole("button", { name: "Back to registration" }));
  expect((screen.getByLabelText("Password") as HTMLInputElement).value).toBe("");
  expect(start).toHaveBeenCalledTimes(1);
});

it("requests a replacement link with email alone and gives generic feedback", async () => {
  history.replaceState(null, "", "/register?resend=1");
  render(<RegisterPage />);
  expect(screen.getByRole("heading", { name: "Request a new verification link" })).toBeTruthy();
  expect(screen.queryByLabelText("Password")).toBeNull();
  expect(screen.queryByRole("link", { name: "Continue with Google" })).toBeNull();
  fireEvent.change(screen.getByLabelText("Email"), { target: { value: address } });
  fireEvent.click(screen.getByRole("button", { name: "Resend verification link" }));
  expect((await screen.findByRole("status")).textContent).toContain("New link requested");
  expect(screen.getByText(/^If .* needs verification/)).toBeTruthy();
  expect(resend).toHaveBeenCalledWith({ email: address });
  expect(start).not.toHaveBeenCalled();
});

it("rejects oversized passwords without truncation", () => {
  render(<RegisterPage />);
  signUp("a".repeat(64) + "1");
  expect(screen.getByRole("alert").textContent).toBe("Password is too long");
  expect(start).not.toHaveBeenCalled();
});
