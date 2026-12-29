"use client";

import { useEffect, useRef, useState } from "react";
import { subscribeAuthEvents } from "@/lib/auth-coordinator";

type RecoveryLink = { token: string; revision: number; status: "ready" | "pending" | "success" };

export type RecoveryFormProps = {
  isSubmitting: boolean;
  submit: (request: (token: string) => Promise<boolean>) => Promise<void>;
};

// Unlike location.hash, this also detects a trailing # with an empty fragment.
const hasFragment = () => window.location.href.includes("#");

/** Fragments never reach HTTP request URLs. Retain the credential only in page memory. */
export const useRecoveryToken = () => {
  const parsed = useRef<RecoveryLink | null>(null);
  const [link, setLink] = useState<RecoveryLink | null>(null);
  useEffect(() => {
    let mounted = true;
    const readLink = () => {
      // Strict Mode can replay setup after the initial fragment has been removed.
      if (!parsed.current || hasFragment()) {
        const values = new URLSearchParams(window.location.hash.slice(1)).getAll("token");
        const token = values.length === 1 && /^[A-Za-z0-9_-]{43}$/.test(values[0]) ? values[0] : "";
        parsed.current = { token, status: "ready", revision: (parsed.current?.revision ?? 0) + 1 };
        window.history.replaceState(window.history.state, "", window.location.pathname + window.location.search);
      }
      queueMicrotask(() => { if (mounted) setLink(parsed.current); });
    };

    const unsubscribe = subscribeAuthEvents(event => {
      if (event === "refreshed" || !parsed.current?.token) return;
      // Drop the credential and unmount the form, even if a reset is revoking its own session.
      parsed.current = { ...parsed.current, token: "" };
      setLink(parsed.current);
    });
    window.addEventListener("hashchange", readLink);
    readLink();
    return () => {
      mounted = false;
      unsubscribe();
      window.removeEventListener("hashchange", readLink);
    };
  }, []);

  async function submit(request: (token: string) => Promise<boolean>) {
    // A replacement fragment takes effect before the browser delivers hashchange.
    if (!link?.token || link.status !== "ready" || parsed.current !== link || hasFragment()) return;
    parsed.current = { ...link, status: "pending" };
    setLink(parsed.current);
    let completed = false;
    try {
      completed = await request(link.token);
    } finally {
      // Only a successful result can survive an account change. Never restore a cleared token.
      if (parsed.current.revision === link.revision && !hasFragment()) {
        parsed.current = completed
          ? { revision: link.revision, token: "", status: "success" }
          : { ...parsed.current, status: "ready" };
        setLink(parsed.current);
      }
    }
  }

  return { link, submit };
};
