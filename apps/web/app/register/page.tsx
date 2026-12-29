"use client";

import { FormEvent, Suspense, useEffect, useRef, useState } from "react";
import { useRouter, useSearchParams } from "next/navigation";
import { useQueryClient } from "@tanstack/react-query";
import { register } from "@/lib/api";
import { getRequestErrorMessage } from "@/lib/request-errors";
import { clearAuthSessionQueries } from "@/lib/auth-session-cache";
import { useFreshAuthSession } from "@/lib/auth/use-fresh-auth-session";
import { useVerificationResend } from "@/lib/auth/use-verification-resend";
import { GoogleAction } from "@/components/auth/google-action";
import { newPasswordError } from "@/lib/auth/new-password";
import { NewPasswordField } from "@/components/auth/new-password-field";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { buttonStyles, formStyles, pageStyles, textStyles } from "@/lib/styles";

const checkingSession = (
  <main className={pageStyles.centered}>
    <div className={pageStyles.statusMessage}>Checking session...</div>
  </main>
);

export default function RegisterPage() {
  return <Suspense fallback={checkingSession}><RegistrationForm /></Suspense>;
}

function RegistrationForm() {
  const resendOnly = useSearchParams().get("resend") === "1";
  const router = useRouter();
  const queryClient = useQueryClient();
  const session = useFreshAuthSession();
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [isSubmitting, setIsSubmitting] = useState(false);
  const [sent, setSent] = useState(false);
  const resend = resendOnly || sent;
  const verification = useVerificationResend(email);
  const requestError = resend ? verification.error : error;
  const pending = useRef(false);

  useEffect(() => {
    if (session.status === "authenticated") router.replace("/dashboard");
    if (session.status === "unauthenticated") clearAuthSessionQueries(queryClient);
  }, [queryClient, router, session.status]);

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (session.status !== "unauthenticated" || pending.current) return;
    const address = email.trim();
    if (resend) {
      if (await verification.resend()) {
        setEmail(address);
        setSent(true);
      }
      return;
    }
    const message = newPasswordError(password);
    if (message) {
      setError(message);
      return;
    }

    pending.current = true;
    setError(null);
    setIsSubmitting(true);

    try {
      await register({ email: address, password });
      setPassword("");
      setEmail(address);
      setSent(true);
    } catch (requestError) {
      setError(getRequestErrorMessage(requestError));
    } finally {
      setIsSubmitting(false);
      pending.current = false;
    }
  }

  if (session.status === "verifying") return checkingSession;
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

  return (
    <main className={pageStyles.centered}>
      <Card variant="auth">
        {sent ? (
          <>
            <h1 className={textStyles.pageTitle}>Check your email</h1>
            <p className={textStyles.description}>
              Check your inbox at <strong className="font-medium wrap-anywhere">{email}</strong> for a verification link. If you haven’t received it within 5 minutes, check your spam folder.
            </p>
          </>
        ) : resendOnly ? (
          <>
            <h1 className={textStyles.pageTitle}>Request a new verification link</h1>
            <p className={textStyles.description}>Enter the email address you used to sign up.</p>
          </>
        ) : (
          <>
            <h1 className={textStyles.pageTitle}>Create account</h1>
            <p className={textStyles.description}>Start with your job search tracker</p>
            <GoogleAction divider="or sign up with your email" />
          </>
        )}

        <form onSubmit={handleSubmit} className={pageStyles.authForm}>
          {!sent && (
            <div>
              <label className={textStyles.label} htmlFor="register-email">Email</label>
              <Input
                id="register-email"
                autoComplete="email"
                maxLength={255}
                value={email}
                disabled={verification.sending}
                onChange={(event) => setEmail(event.target.value)}
                type="email"
                variant="auth"
                required
              />
            </div>
          )}
          {!resend && (
            <NewPasswordField id="register-password" label="Password" value={password} onChange={setPassword} />
          )}
          {requestError && <div className={formStyles.error} role="alert">{requestError}</div>}
          {sent && verification.message && (
            <p className={textStyles.helper} role="status">{verification.message}</p>
          )}
          <Button variant={sent ? "secondary" : "primary"} disabled={resend ? verification.disabled : isSubmitting} type="submit">
            {resend
              ? verification.countdown ?? (verification.sending ? "Requesting link..." : "Resend verification link")
              : (isSubmitting ? "Signing up..." : "Sign up")}
          </Button>
          {sent && (
            <Button type="button" variant="ghost" disabled={verification.sending} onClick={() => {
              setError(null);
              verification.clearFeedback();
              setSent(false);
            }}>
              {resendOnly ? "Use a different email" : "Back to registration"}
            </Button>
          )}
        </form>

        <p className={pageStyles.authFooter}>
          Already have an account?{" "}
          <a className={buttonStyles.link} href="/login">Sign in</a>
        </p>
      </Card>
    </main>
  );
}
