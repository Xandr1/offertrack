"use client";

import { useEffect, useRef, useState } from "react";
import { ApiError, resendVerificationEmail } from "@/lib/api";
import { getRequestErrorMessage } from "@/lib/request-errors";

const cooldownMs = 120_000;

function retryDelay(header: string | null) {
  if (header && /^\d+$/.test(header)) {
    const ms = Number(header) * 1000;
    if (Number.isSafeInteger(ms)) return ms;
  }
  if (header?.endsWith("GMT")) {
    const date = Date.parse(header);
    if (Number.isFinite(date)) return Math.max(0, date - Date.now());
  }
  return cooldownMs;
}

const twoDigits = (n: number) => String(n).padStart(2, "0");

export function useVerificationResend(email: string) {
  const address = email.trim();
  const key = address.toLowerCase();
  const pending = useRef(false);
  const [sending, setSending] = useState(false);
  const [deadlines, setDeadlines] = useState(() => new Map<string, number>());
  const [now, setNow] = useState(Date.now);
  const [feedback, setFeedback] = useState<{ key: string; error: string | null; limited?: boolean } | null>(null);
  const deadline = deadlines.get(key) ?? 0;
  const remaining = Math.max(0, Math.ceil((deadline - now) / 1000));
  const waiting = remaining > 0;
  const ticking = Array.from(deadlines.values()).some(until => until > now);

  useEffect(() => {
    if (!ticking) return;
    const tick = () => setNow(Date.now());
    const timer = window.setInterval(tick, 1000);
    document.addEventListener("visibilitychange", tick);
    return () => {
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", tick);
    };
  }, [ticking]);

  async function resend() {
    if (!address || pending.current || deadline > Date.now()) return false;
    pending.current = true;
    setSending(true);
    setFeedback(null);
    let delay = 0;
    try {
      await resendVerificationEmail({ email: address });
      delay = cooldownMs;
      setFeedback({ key, error: null });
      return true;
    } catch (error) {
      if (error instanceof ApiError && error.status === 429) {
        delay = retryDelay(error.retryAfter);
        setFeedback({ key, error: "Too many requests. Please wait before trying again.", limited: true });
      } else {
        setFeedback({ key, error: getRequestErrorMessage(error) });
      }
      return false;
    } finally {
      if (delay > 0) {
        const start = Date.now();
        setNow(start);
        setDeadlines(previous => new Map(previous).set(key, start + delay));
      }
      pending.current = false;
      setSending(false);
    }
  }

  return {
    resend,
    clearFeedback: () => setFeedback(null),
    sending,
    disabled: sending || waiting,
    countdown: waiting ? `Resend in ${twoDigits(Math.floor(remaining / 60))}:${twoDigits(remaining % 60)}` : null,
    message: feedback?.key === key && !feedback.error ? "New link requested." : null,
    error: feedback?.key === key && (!feedback.limited || waiting) ? feedback.error : null,
  };
}
