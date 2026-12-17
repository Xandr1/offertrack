"use client";

import { FormEvent, useEffect, useRef, useState } from "react";
import { useRouter } from "next/navigation";
import { useQueryClient } from "@tanstack/react-query";
import { register, resendVerificationEmail } from "@/lib/api";
import { getRequestErrorMessage, resolveRequestError } from "@/lib/request-errors";
import { clearAuthSessionQueries } from "@/lib/auth-session-cache";
import { useFreshAuthSession } from "@/lib/auth/use-fresh-auth-session";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { buttonStyles, formStyles, pageStyles, textStyles } from "@/lib/styles";

export default function RegisterPage() {
  const router = useRouter();
  const queryClient = useQueryClient();
  const session = useFreshAuthSession();
  const [email, setEmail] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [isSubmitting, setIsSubmitting] = useState(false);
  const [registeredEmail, setRegisteredEmail] = useState<string | null>(null);
  const pending = useRef(false);

  useEffect(() => {
    if (session.status === "authenticated") router.replace("/dashboard");
    if (session.status === "unauthenticated") clearAuthSessionQueries(queryClient);
  }, [queryClient, router, session.status]);

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    await requestLink(email.trim(), false);
  }

  async function requestLink(address: string, resend: boolean) {
    if (session.status !== "unauthenticated" || pending.current) return;
    pending.current = true;
    setError(null);
    setIsSubmitting(true);

    try {
      const send = resend ? resendVerificationEmail : register;
      await send({ email: address });
      setRegisteredEmail(address);
    } catch (requestError) {
      const resolvedError = await resolveRequestError(requestError);
      setError(resolvedError.message);
    } finally {
      setIsSubmitting(false);
      pending.current = false;
    }
  }

  if (session.status === "verifying") {
    return (
      <main className={pageStyles.centered}>
        <div className={pageStyles.statusMessage}>Checking session...</div>
      </main>
    );
  }

  if (session.status === "authenticated") return null;

  if (session.status === "error") {
    return (
      <main className={pageStyles.centered}>
        <Card variant="auth">
          <h1 className={textStyles.pageTitle}>Could not check your session</h1>
          <p className={formStyles.error} role="alert">{getRequestErrorMessage(session.error)}</p>
          <Button className="mt-4" onClick={session.retry} variant="secondary">Retry</Button>
        </Card>
      </main>
    );
  }

  if (registeredEmail) {
    return (
      <main className={pageStyles.centered}>
        <RegisterSuccessState
          email={registeredEmail}
          error={error}
          isSubmitting={isSubmitting}
          onResend={() => void requestLink(registeredEmail, true)}
          onBack={() => {
            setError(null);
            setRegisteredEmail(null);
          }}
        />
      </main>
    );
  }

  return (
    <main className={pageStyles.centered}>
      <Card variant="auth">
        <h1 className={textStyles.pageTitle}>Create account</h1>
        <p className={textStyles.description}>
          Enter your email to get a link and set your password.
        </p>

        <form onSubmit={handleSubmit} className={pageStyles.authForm}>
          <div>
            <label className={textStyles.label} htmlFor="register-email">Email</label>
            <Input
              id="register-email"
              autoComplete="email"
              maxLength={255}
              value={email}
              onChange={(event) => setEmail(event.target.value)}
              type="email"
              variant="auth"
              required
            />
          </div>

          {error && <div className={formStyles.error} role="alert">{error}</div>}

          <Button variant="primary" disabled={isSubmitting} type="submit">
            Send verification link
          </Button>
          <Button
            variant="secondary"
            disabled={isSubmitting}
            onClick={(event) => {
              if (event.currentTarget.form?.reportValidity()) void requestLink(email.trim(), true);
            }}
          >
            Resend verification link
          </Button>
        </form>

        <p className={pageStyles.authFooter}>
          Already have an account?{" "}
          <a className={buttonStyles.link} href="/login">
            Sign in
          </a>
        </p>
      </Card>
    </main>
  );
}

type RegisterSuccessStateProps = {
  email: string;
  error: string | null;
  isSubmitting: boolean;
  onResend: () => void;
  onBack: () => void;
};

const RegisterSuccessState = ({ email, error, isSubmitting, onResend, onBack }: RegisterSuccessStateProps) => (
  <Card variant="auth">
    <h1 className={textStyles.pageTitle}>Check your email</h1>
    <p className={textStyles.description}>
      If {email} needs verification, you’ll receive a link to finish setting up your account.
    </p>
    <div className={pageStyles.authForm}>
      {error && <div className={formStyles.error} role="alert">{error}</div>}
      <Button variant="secondary" disabled={isSubmitting} onClick={onResend}>
        {isSubmitting ? "Requesting link..." : "Resend verification link"}
      </Button>
      <Button variant="ghost" disabled={isSubmitting} onClick={onBack}>
        Back to registration
      </Button>
    </div>
    <p className={pageStyles.authFooter}>
      Already have an account?{" "}
      <a className={buttonStyles.link} href="/login">
        Sign in
      </a>
    </p>
  </Card>
);
