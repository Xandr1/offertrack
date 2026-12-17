"use client";

import { useEffect, useRef, useState } from "react";

type RecoveryLink = { token: string; revision: number };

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
        parsed.current = { token, revision: (parsed.current?.revision ?? 0) + 1 };
        window.history.replaceState(window.history.state, "", window.location.pathname + window.location.search);
      }
      const current = parsed.current;
      queueMicrotask(() => { if (mounted) setLink(current); });
    };

    window.addEventListener("hashchange", readLink);
    readLink();
    return () => {
      mounted = false;
      window.removeEventListener("hashchange", readLink);
    };
  }, []);

  // A new fragment takes effect before the browser delivers its hashchange event.
  return { link, isCurrent: () => parsed.current === link && !hasFragment() };
};
