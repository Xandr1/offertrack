/** @jest-environment jsdom */
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { register, resendVerificationEmail } from "@/lib/api";
import RegisterPage from "./page";

jest.mock("next/navigation", () => ({ useRouter: () => ({ replace: jest.fn() }) }));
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
  start.mockReset().mockResolvedValue({ emailVerificationRequired: true });
  resend.mockReset().mockResolvedValue({ ok: true });
});

it("starts registration with only an email and offers a neutral resend", async () => {
  render(<RegisterPage />);
  expect(screen.queryByLabelText(/password|name/i)).toBeNull();
  fireEvent.change(screen.getByLabelText("Email"), { target: { value: address } });
  fireEvent.click(screen.getByRole("button", { name: "Send verification link" }));

  await screen.findByRole("heading", { name: "Check your email" });
  expect(start).toHaveBeenCalledWith({ email: address });
  expect(screen.getByText(/^If .* needs verification/)).toBeTruthy();
  expect(screen.getByRole("link", { name: "Sign in" }).getAttribute("href")).toBe("/login");

  fireEvent.click(screen.getByRole("button", { name: "Resend verification link" }));
  await waitFor(() => {
    expect(resend).toHaveBeenCalledWith({ email: address });
    expect(screen.getByRole("button", { name: "Resend verification link" })).toBeTruthy();
  });
});

it("lets a visitor start registration after a standalone resend without reloading", async () => {
  render(<RegisterPage />);
  fireEvent.change(screen.getByLabelText("Email"), { target: { value: address } });
  fireEvent.click(screen.getByRole("button", { name: "Resend verification link" }));

  await screen.findByRole("heading", { name: "Check your email" });
  expect(resend).toHaveBeenCalledWith({ email: address });
  expect(start).not.toHaveBeenCalled();

  fireEvent.click(screen.getByRole("button", { name: "Back to registration" }));
  const updatedAddress = "updated@example.invalid";
  fireEvent.change(screen.getByLabelText("Email"), { target: { value: updatedAddress } });
  fireEvent.click(screen.getByRole("button", { name: "Send verification link" }));

  await screen.findByRole("heading", { name: "Check your email" });
  expect(start).toHaveBeenCalledTimes(1);
  expect(start).toHaveBeenCalledWith({ email: updatedAddress });
  expect(resend).toHaveBeenCalledTimes(1);
});
