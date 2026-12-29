"use client";

import { FormEvent, Suspense, useEffect, useRef, useState } from "react";
import { useRouter, useSearchParams } from "next/navigation";
import { useQueryClient } from "@tanstack/react-query";
import { register, resendVerificationEmail } from "@/lib/api";
import { getRequestErrorMessage } from "@/lib/request-errors";
import { clearAuthSessionQueries } from "@/lib/auth-session-cache";
import { useFreshAuthSession } from "@/lib/auth/use-fresh-auth-session";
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
  const [sent, setSent] = useState<"registered" | "resent" | null>(null);
  const resend = resendOnly || sent !== null;
  const pending = useRef(false);

  useEffect(() => {
    if (session.status === "authenticated") router.replace("/dashboard");
    if (session.status === "unauthenticated") clearAuthSessionQueries(queryClient);
  }, [queryClient, router, session.status]);

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (session.status !== "unauthenticated" || pending.current) return;
    const message = !resend && newPasswordError(password);
    if (message) {
      setError(message);
      return;
    }

    const address = email.trim();
    pending.current = true;
    setError(null);
    setIsSubmitting(true);

    try {
      if (resend) await resendVerificationEmail({ email: address });
      else await register({ email: address, password });
      setPassword("");
      setEmail(address);
      setSent(resend ? "resent" : "registered");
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
              If {email} needs verification, you’ll receive a link to finish setting up your account.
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
          {error && <div className={formStyles.error} role="alert">{error}</div>}
          {sent === "resent" && !isSubmitting && !error && (
            <p className={textStyles.helper} role="status">New link requested. Check your inbox and spam folder.</p>
          )}
          <Button variant={sent ? "secondary" : "primary"} disabled={isSubmitting} type="submit">
            {resend
              ? (isSubmitting ? "Requesting link..." : "Resend verification link")
              : (isSubmitting ? "Signing up..." : "Sign up")}
          </Button>
          {sent && (
            <Button type="button" variant="ghost" disabled={isSubmitting} onClick={() => {
              setError(null);
              setSent(null);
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
