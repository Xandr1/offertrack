"use client";

import { FormEvent, useState } from "react";
import { newPasswordError } from "@/lib/auth/new-password";
import { type RecoveryFormProps, useRecoveryToken } from "@/lib/auth/use-recovery-token";
import { resetPassword } from "@/lib/api";
import { getRequestErrorMessage } from "@/lib/request-errors";
import { NewPasswordField } from "@/components/auth/new-password-field";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { buttonStyles, formStyles, pageStyles, textStyles } from "@/lib/styles";

export const ResetPasswordClient = () => {
  const { link, submit } = useRecoveryToken();
  if (!link) return <main className={pageStyles.centered}>Checking your reset link.</main>;

  return (
    <main className={pageStyles.centered}>
      {link.token ? (
        <ResetPasswordForm key={link.revision} isSubmitting={link.status === "pending"} submit={submit} />
      ) : link.status === "pending" ? (
        <p role="status">Resetting password...</p>
      ) : (
        <ResetPasswordStatus status={link.status === "success" ? "success" : "missing-token"} />
      )}
    </main>
  );
};

const ResetPasswordForm = ({ isSubmitting, submit }: RecoveryFormProps) => {
  const [newPassword, setNewPassword] = useState("");
  const [confirmPassword, setConfirmPassword] = useState("");
  const [error, setError] = useState<string | null>(null);

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setError(null);
    const message = newPasswordError(newPassword);
    if (message) {
      setError(message);
      return;
    }

    if (newPassword !== confirmPassword) {
      setError("Passwords do not match.");
      return;
    }

    try {
      await submit(async token => (await resetPassword({ token, newPassword })).ok);
    } catch (requestError) {
      setError(getRequestErrorMessage(requestError));
    }
  }

  return (
    <Card variant="auth">
      <h1 className={textStyles.pageTitle}>Choose a new password</h1>
      <p className={textStyles.description}>
        Enter a new password for your OfferTrack account.
      </p>

      <form onSubmit={handleSubmit} className={pageStyles.authForm}>
        <NewPasswordField id="reset-password-new" value={newPassword} onChange={setNewPassword} />

        <div>
          <label className={textStyles.label} htmlFor="reset-password-confirm">
            Confirm password
          </label>
          <Input
            id="reset-password-confirm"
            autoComplete="new-password"
            value={confirmPassword}
            onChange={(event) => setConfirmPassword(event.target.value)}
            type="password"
            variant="auth"
            required
          />
        </div>

        {error && <div className={formStyles.error} role="alert">{error}</div>}

        <Button variant="primary" disabled={isSubmitting} type="submit">
          {isSubmitting ? "Resetting..." : "Reset password"}
        </Button>
      </form>

      <p className={pageStyles.authFooter}>
        <a className={buttonStyles.link} href="/login">
          Back to sign in
        </a>
      </p>
    </Card>
  );
};

type ResetPasswordStatusProps = {
  status: "missing-token" | "success";
};

export const ResetPasswordStatus = ({ status }: ResetPasswordStatusProps) => {
  if (status === "success") {
    return (
      <Card variant="auth">
        <h1 className={textStyles.pageTitle}>Password reset</h1>
        <p className={textStyles.description}>
          Your password has been reset. You can now sign in.
        </p>
        <p className={pageStyles.authFooter}>
          <a className={buttonStyles.link} href="/login">
            Sign in
          </a>
        </p>
      </Card>
    );
  }

  return (
    <Card variant="auth">
      <h1 className={textStyles.pageTitle}>Reset link missing</h1>
      <div className="mt-4">
        <div className={formStyles.error}>
          Open the password reset link from your email.
        </div>
      </div>
      <p className={pageStyles.authFooter}>
        <a className={buttonStyles.link} href="/forgot-password">
          Request a new link
        </a>
      </p>
    </Card>
  );
};
