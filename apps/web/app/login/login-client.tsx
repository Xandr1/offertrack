"use client";

import { FormEvent, useEffect, useState } from "react";
import { useRouter, useSearchParams } from "next/navigation";
import { useQueryClient } from "@tanstack/react-query";
import {
  getErrorMessage,
  login,
  resendVerificationEmail,
} from "@/lib/api";
import { clearAuthSessionQueries } from "@/lib/auth-session-cache";
import { useFreshAuthSession } from "@/lib/auth/use-fresh-auth-session";
import {
  getRequestErrorMessage,
  isEmailNotVerifiedError,
  resolveRequestError,
} from "@/lib/request-errors";
import { GoogleAction } from "@/components/auth/google-action";
import { Card } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Button } from "@/components/ui/button";
import { buttonStyles, formStyles, pageStyles, textStyles } from "@/lib/styles";

export const LoginClient = () => {
  const router = useRouter();
  const queryClient = useQueryClient();
  const searchParams = useSearchParams();
  const oauthError = searchParams.get("oauthError");

  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [isSubmitting, setIsSubmitting] = useState(false);
  const [requiresEmailVerification, setRequiresEmailVerification] =
    useState(false);
  const [isResendingVerification, setIsResendingVerification] = useState(false);
  const [resendMessage, setResendMessage] = useState<string | null>(null);
  const [resendError, setResendError] = useState<string | null>(null);

  const session = useFreshAuthSession();

  useEffect(() => {
    if (session.status === "authenticated") {
      router.replace("/dashboard");
    }
  }, [router, session.status]);

  useEffect(() => {
    if (session.status === "unauthenticated") {
      clearAuthSessionQueries(queryClient);
    }
  }, [queryClient, session.status]);

  const handleSubmit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    setError(null);
    setRequiresEmailVerification(false);
    setResendMessage(null);
    setResendError(null);
    setIsSubmitting(true);

    try {
      await login({ email, password });
      clearAuthSessionQueries(queryClient);
      router.push("/dashboard");
    } catch (requestError) {
      if (isEmailNotVerifiedError(requestError)) {
        setRequiresEmailVerification(true);
        return;
      }

      const resolvedError = await resolveRequestError(requestError);
      setError(resolvedError.message);
    } finally {
      setIsSubmitting(false);
    }
  };

  const handleResendVerification = async () => {
    setIsResendingVerification(true);
    setResendMessage(null);
    setResendError(null);

    try {
      await resendVerificationEmail({ email });
      setResendMessage("If this address needs verification, you’ll receive another link.");
    } catch (requestError) {
      setResendError(getRequestErrorMessage(requestError));
    } finally {
      setIsResendingVerification(false);
    }
  };

  const handleEmailChange = (value: string) => {
    setEmail(value);
    setRequiresEmailVerification(false);
    setResendMessage(null);
    setResendError(null);
  };

  const handlePasswordChange = (value: string) => {
    setPassword(value);
    setRequiresEmailVerification(false);
    setResendMessage(null);
    setResendError(null);
  };

  if (session.status === "verifying") {
    return (
      <main className={pageStyles.centered}>
        <div className={pageStyles.statusMessage}>Checking session...</div>
      </main>
    );
  }

  if (session.status === "authenticated") {
    return null;
  }

  const sessionError =
    session.status === "error" ? getErrorMessage(session.error) : null;

  return (
    <main className={pageStyles.centered}>
      <Card variant="auth">
        <h1 className={textStyles.pageTitle}>Sign in</h1>
        <p className={textStyles.description}>
          Continue to your job search tracker.
        </p>

        <GoogleAction divider="or sign in with email" />

        <form onSubmit={handleSubmit} className={pageStyles.authForm}>
          <div>
            <label className={textStyles.label} htmlFor="login-email">
              Email
            </label>
            <Input
              id="login-email"
              autoComplete="email"
              value={email}
              onChange={(event) => handleEmailChange(event.target.value)}
              type="email"
              variant="auth"
              required
            />
          </div>

          <div>
            <div className="flex items-center justify-between gap-3">
              <label className={textStyles.label} htmlFor="login-password">
                Password
              </label>
              <a className={buttonStyles.link} href="/forgot-password">
                Forgot password?
              </a>
            </div>
            <Input
              id="login-password"
              autoComplete="current-password"
              value={password}
              onChange={(event) => handlePasswordChange(event.target.value)}
              type="password"
              variant="auth"
              required
            />
          </div>

          <LoginGoogleOAuthErrorMessage oauthError={oauthError} />
          {sessionError && <div className={formStyles.error}>{sessionError}</div>}
          {error && <div className={formStyles.error}>{error}</div>}
          {requiresEmailVerification && (
            <LoginEmailVerificationMessage
              isResending={isResendingVerification}
              resendError={resendError}
              resendMessage={resendMessage}
              onResend={handleResendVerification}
            />
          )}

          <Button variant="primary" disabled={isSubmitting} type="submit">
            {isSubmitting ? "Signing in..." : "Sign in"}
          </Button>
        </form>

        <p className={pageStyles.authFooter}>
          No account?{" "}
          <a className={buttonStyles.link} href="/register">
            Create one
          </a>
        </p>
      </Card>
    </main>
  );
};

export const LoginGoogleOAuthErrorMessage = ({
  oauthError,
}: {
  oauthError: string | null;
}) => {
  if (oauthError !== "google") {
    return null;
  }

  return (
    <div className={formStyles.error}>
      Could not sign in with Google. Use your existing sign-in method or register with email.
    </div>
  );
};

type LoginEmailVerificationMessageProps = {
  isResending: boolean;
  resendError: string | null;
  resendMessage: string | null;
  onResend: () => void;
};

export const LoginEmailVerificationMessage = ({
  isResending,
  resendError,
  resendMessage,
  onResend,
}: LoginEmailVerificationMessageProps) => (
  <div className="rounded-xl border border-amber-200 bg-amber-50 px-3 py-2 text-sm text-amber-900">
    <p>Please verify your email before signing in.</p>
    <Button
      className="mt-3"
      disabled={isResending}
      onClick={onResend}
      variant="secondary"
    >
      {isResending ? "Sending..." : "Resend verification email"}
    </Button>
    {resendMessage && <p className="mt-2 text-amber-900">{resendMessage}</p>}
    {resendError && <p className="mt-2 text-red-700">{resendError}</p>}
  </div>
);
