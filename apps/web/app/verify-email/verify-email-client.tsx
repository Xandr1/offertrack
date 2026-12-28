"use client";

import { FormEvent, useRef, useState } from "react";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { confirmEmail, getPasswordValidationMessage, verifyEmail } from "@/lib/api";
import { newPasswordError, passwordHelp } from "@/lib/auth/new-password";
import { useRecoveryToken } from "@/lib/auth/use-recovery-token";
import { getRequestErrorMessage } from "@/lib/request-errors";
import { buttonStyles, formStyles, pageStyles, textStyles } from "@/lib/styles";

export const VerifyEmailClient = () => {
  const { link, isCurrent } = useRecoveryToken();

  return (
    <main className={pageStyles.centered}>
      {!link ? (
        <VerifyEmailStatus status="loading" />
      ) : link.token ? (
        <VerifyEmailForm key={link.revision} token={link.token} isCurrent={isCurrent} />
      ) : (
        <VerifyEmailStatus status="missing-token" />
      )}
    </main>
  );
};

function VerifyEmailForm({ token, isCurrent }: { token: string; isCurrent: () => boolean }) {
  const pending = useRef(false);
  const [newPassword, setNewPassword] = useState("");
  const [confirmPassword, setConfirmPassword] = useState("");
  const [name, setName] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [isSubmitting, setIsSubmitting] = useState(false);
  const [step, setStep] = useState<"confirm" | "password" | "verified">("confirm");

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (pending.current || !isCurrent()) return;
    if (step === "password") {
      const message = newPasswordError(newPassword);
      if (message || newPassword !== confirmPassword) {
        setError(message ?? "Passwords must match.");
        return;
      }
    }

    pending.current = true;
    setIsSubmitting(true);
    setError(null);
    try {
      const result = step === "confirm"
        ? await confirmEmail(token)
        : await verifyEmail({ token, newPassword, name: name.trim() || undefined });
      if (isCurrent()) {
        setNewPassword("");
        setConfirmPassword("");
        setName("");
        setStep(result.verified ? "verified" : "password");
      }
    } catch (requestError) {
      if (!isCurrent()) return;
      setError(getPasswordValidationMessage(requestError) ?? getRequestErrorMessage(requestError));
    } finally {
      if (isCurrent()) {
        setIsSubmitting(false);
        pending.current = false;
      }
    }
  }

  if (step === "verified") return <VerifyEmailStatus status="success" />;

  if (step === "confirm") {
    return (
      <Card variant="auth">
        <h1 className={textStyles.pageTitle}>Confirm your email</h1>
        <p className={textStyles.description}>
          Only confirm if you signed up for OfferTrack and chose the password in this browser.
        </p>
        <form className={pageStyles.authForm} onSubmit={handleSubmit}>
          {error && <div className={formStyles.error} role="alert">{error}</div>}
          <Button type="submit" variant="primary" disabled={isSubmitting}>
            {isSubmitting ? "Confirming..." : "Confirm email"}
          </Button>
          <Button type="button" variant="secondary" disabled={isSubmitting} onClick={() => {
            setError(null);
            setStep("password");
          }}>
            Set a different password
          </Button>
        </form>
        <VerificationLinkFooter />
      </Card>
    );
  }

  return (
    <Card variant="auth">
      <h1 className={textStyles.pageTitle}>Set your password</h1>
      <p className={textStyles.description}>Set a password to verify your email and finish creating your account.</p>
      <form className={pageStyles.authForm} onSubmit={handleSubmit}>
        <div>
          <label className={textStyles.label} htmlFor="verify-email-password">New password</label>
          <Input
            id="verify-email-password"
            autoComplete="new-password"
            aria-describedby="verify-email-password-help"
            value={newPassword}
            onChange={(event) => setNewPassword(event.target.value)}
            type="password"
            variant="auth"
            required
          />
          <p className={textStyles.helper} id="verify-email-password-help">
            {passwordHelp}
          </p>
        </div>
        <div>
          <label className={textStyles.label} htmlFor="verify-email-confirm">Confirm password</label>
          <Input
            id="verify-email-confirm"
            autoComplete="new-password"
            value={confirmPassword}
            onChange={(event) => setConfirmPassword(event.target.value)}
            type="password"
            variant="auth"
            required
          />
        </div>
        <div>
          <label className={textStyles.label} htmlFor="verify-email-name">Name (optional)</label>
          <Input
            id="verify-email-name"
            autoComplete="name"
            maxLength={100}
            value={name}
            onChange={(event) => setName(event.target.value)}
            type="text"
            variant="auth"
          />
        </div>
        {error && <div className={formStyles.error} role="alert">{error}</div>}
        <Button type="submit" variant="primary" disabled={isSubmitting}>
          {isSubmitting ? "Verifying email..." : "Verify email and set password"}
        </Button>
      </form>
      <VerificationLinkFooter />
    </Card>
  );
}

function VerificationLinkFooter() {
  return (
    <p className={pageStyles.authFooter}>
      <a className={buttonStyles.link} href="/register">Request a new verification link</a>
    </p>
  );
}

export const VerifyEmailStatus = ({ status }: { status: "loading" | "success" | "missing-token" }) => {
  if (status === "loading") {
    return (
      <Card variant="auth">
        <h1 className={textStyles.pageTitle}>Opening verification link</h1>
      </Card>
    );
  }

  if (status === "success") {
    return (
      <Card variant="auth">
        <h1 className={textStyles.pageTitle}>Email verified</h1>
        <p className={textStyles.description}>Your password is set. You can now sign in.</p>
        <p className={pageStyles.authFooter}>
          <a className={buttonStyles.link} href="/login">Sign in</a>
        </p>
      </Card>
    );
  }

  return (
    <Card variant="auth">
      <h1 className={textStyles.pageTitle}>Verification link missing</h1>
      <p className={textStyles.description}>Open the verification link from your email.</p>
      <VerificationLinkFooter />
    </Card>
  );
};
