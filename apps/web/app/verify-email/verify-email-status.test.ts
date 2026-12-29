import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { VerifyEmailStatus } from "./verify-email-client";

describe("VerifyEmailStatus", () => {
  it("renders success state", () => {
    const markup = renderToStaticMarkup(
      React.createElement(VerifyEmailStatus, { status: "success" }),
    );

    expect(markup).toContain("Email verified");
    expect(markup).toContain("You can now sign in.");
  });

  it("offers a new verification link when the fragment is missing", () => {
    const markup = renderToStaticMarkup(
      React.createElement(VerifyEmailStatus, {
        status: "missing-token",
      }),
    );

    expect(markup).toContain("Verification link missing");
    expect(markup).toContain('href="/register?resend=1"');
  });
});
