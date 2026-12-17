/** @jest-environment jsdom */
import React, { StrictMode } from "react";
import { act, fireEvent, render, screen } from "@testing-library/react";
import { VerifyEmailClient } from "./verify-email-client";
import { NetworkError, verifyEmail } from "@/lib/api";

jest.mock("@/lib/api", () => ({
  ...jest.requireActual("@/lib/api"), verifyEmail: jest.fn(),
}));
const verify = jest.mocked(verifyEmail);
const token = "a".repeat(43);

beforeEach(() => { verify.mockReset(); });

it("clears the fragment and requires an explicit submit under effect replay", async () => {
  history.replaceState(null, "", "/verify-email#token=" + token);
  let finish!: (result: { verified: boolean }) => void;
  verify.mockImplementation(() => new Promise(resolve => { finish = resolve; }));
  render(<StrictMode><VerifyEmailClient /></StrictMode>);
  await screen.findByRole("heading", { name: "Set your password" });
  expect(location.hash).toBe("");
  expect(verify).not.toHaveBeenCalled();
  expect(document.body.textContent).not.toContain(token);

  fireEvent.change(screen.getByLabelText("New password"), { target: { value: "Password1" } });
  fireEvent.change(screen.getByLabelText("Confirm password"), { target: { value: "Password1" } });
  fireEvent.change(screen.getByLabelText("Name (optional)"), { target: { value: "New User" } });
  const form = screen.getByRole("button", { name: "Verify email and set password" }).closest("form")!;
  fireEvent.submit(form);
  fireEvent.submit(form);
  expect(verify).toHaveBeenCalledTimes(1);
  expect(verify).toHaveBeenCalledWith({ token, newPassword: "Password1", name: "New User" });
  await act(async () => finish({ verified: true }));
  expect(screen.getByRole("heading", { name: "Email verified" })).toBeTruthy();
  expect(screen.getByRole("link", { name: "Sign in" }).getAttribute("href")).toBe("/login");
});

it("loses the in-memory token when the page loads again without a fragment", async () => {
  history.replaceState(null, "", "/verify-email#token=" + token);
  const first = render(<VerifyEmailClient />);
  await screen.findByRole("heading", { name: "Set your password" });
  first.unmount();
  render(<VerifyEmailClient />);
  await screen.findByRole("heading", { name: "Verification link missing" });
  expect(verify).not.toHaveBeenCalled();
});

it("checks confirmation and allows another submit after a network error", async () => {
  history.replaceState(null, "", "/verify-email#token=" + token);
  verify.mockRejectedValueOnce(new NetworkError()).mockResolvedValueOnce({ verified: true });
  render(<VerifyEmailClient />);
  await screen.findByRole("heading", { name: "Set your password" });
  fireEvent.change(screen.getByLabelText("New password"), { target: { value: "Password1" } });
  fireEvent.change(screen.getByLabelText("Confirm password"), { target: { value: "Different1" } });
  const submit = screen.getByRole("button", { name: "Verify email and set password" });
  fireEvent.click(submit);
  expect(screen.getByRole("alert").textContent).toBe("Passwords must match.");
  expect(verify).not.toHaveBeenCalled();

  fireEvent.change(screen.getByLabelText("Confirm password"), { target: { value: "Password1" } });
  fireEvent.click(submit);
  expect((await screen.findByRole("alert")).textContent).toMatch(/connect to the server/i);
  fireEvent.click(submit);
  await screen.findByRole("heading", { name: "Email verified" });
  expect(verify).toHaveBeenCalledTimes(2);
});

it("rejects old query-format links without submitting their tokens", async () => {
  history.replaceState(null, "", "/verify-email?token=" + token);
  render(<VerifyEmailClient />);
  await screen.findByText("Verification link missing");
  expect(screen.getByRole("link", { name: "Request a new verification link" }).getAttribute("href")).toBe("/register");
  expect(verify).not.toHaveBeenCalled();
});
it("keeps the initial parsing state separate from a missing link", async () => {
  history.replaceState(null, "", "/verify-email");
  render(<VerifyEmailClient />);
  expect(screen.getByText("Opening verification link")).toBeTruthy();
  await screen.findByText("Verification link missing");
});
