"use client";

import { FormEvent, useEffect, useRef, useState } from "react";
import { useRouter } from "next/navigation";
import { useQueryClient } from "@tanstack/react-query";
import { register, resendVerificationEmail } from "@/lib/api";
import { getRequestErrorMessage, resolveRequestError } from "@/lib/request-errors";
import { clearAuthSessionQueries } from "@/lib/auth-session-cache";
import { useFreshAuthSession } from "@/lib/auth/use-fresh-auth-session";
import { GoogleAction } from "@/components/auth/google-action";
import { newPasswordError, passwordHelp } from "@/lib/auth/new-password";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { buttonStyles, formStyles, pageStyles, textStyles } from "@/lib/styles";

export default function RegisterPage() {
  const router = useRouter();
  const queryClient = useQueryClient();
  const session = useFreshAuthSession();
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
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
    const message = newPasswordError(password);
    if (message) {
      setError(message);
      return;
    }
    await requestLink(email.trim(), false);
  }

  async function requestLink(address: string, resend: boolean) {
    if (session.status !== "unauthenticated" || pending.current) return;
    pending.current = true;
    setError(null);
    setIsSubmitting(true);

    try {
      if (resend) await resendVerificationEmail({ email: address });
      else await register({ email: address, password });
      setPassword("");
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
        <p className={textStyles.description}>Start with your job search tracker</p>

        <GoogleAction divider="or sign up with your email" />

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

          <div>
            <label className={`block ${textStyles.label}`} htmlFor="register-password">Password</label>
            <Input
              id="register-password"
              autoComplete="new-password"
              aria-describedby="register-password-help"
              value={password}
              onChange={(event) => setPassword(event.target.value)}
              type="password"
              variant="auth"
              required
            />
            <p className={`${textStyles.helper} text-balance`} id="register-password-help">{passwordHelp}</p>
          </div>

          {error && <div className={formStyles.error} role="alert">{error}</div>}

          <Button variant="primary" disabled={isSubmitting} type="submit">
            {isSubmitting ? "Signing up..." : "Sign up"}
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
