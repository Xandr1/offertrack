"use client";

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { usePathname } from "next/navigation";
import { Fragment, ReactNode, useEffect, useState } from "react";
import { authState, subscribeAuthEvents } from "@/lib/auth-coordinator";
import { clearAuthSessionQueries } from "@/lib/auth-session-cache";
import { ApiError } from "@/lib/api/errors";

type ProvidersProps = {
  children: ReactNode;
};

const createQueryClient = () =>
  new QueryClient({
    defaultOptions: {
      queries: {
        staleTime: 5 * 60 * 1000,
        refetchOnMount: true,
        refetchOnWindowFocus: true,
        refetchOnReconnect: true,
        retry: (count, error) => !authState().signedOut &&
          !(error instanceof ApiError && (error.status === 401 || error.status === 403)) && count < 2,
      },
    },
  });

export function Providers({ children }: ProvidersProps) {
  const pathname = usePathname();
  // Keep only the recovery page mounted. useRecoveryToken clears its form on identity changes.
  const recovery = pathname === "/reset-password" || pathname === "/verify-email";
  const [queryClient, setQueryClient] = useState(createQueryClient);
  const [authGeneration, setAuthGeneration] = useState(0);
  useEffect(() => subscribeAuthEvents(event => {
    if (event === "refreshed") return;
    clearAuthSessionQueries(queryClient);
    queryClient.getMutationCache().clear();
    // In-flight optimistic rollbacks or success handlers may still target the old
    // client after unmount. An identity change gets its own cache instance.
    setQueryClient(createQueryClient());
    setAuthGeneration(value => value + 1);
  }), [queryClient]);

  return (
    <QueryClientProvider client={queryClient}>
      <Fragment key={recovery ? pathname : authGeneration}>{children}</Fragment>
    </QueryClientProvider>
  );
}
