"use client";

import { useQuery } from "@tanstack/react-query";
import { listApplications } from "@/lib/api";
import type { ApplicationsListParams } from "@/lib/api";
import { queryKeys } from "@/lib/query-keys";

export const useApplicationsQuery = (
  params: ApplicationsListParams,
  expectedUserId: string,
  enabled = true,
) => {
  return useQuery({
    queryFn: () => listApplications(params, expectedUserId),
    queryKey: queryKeys.applications.list(params),
    retry: false,
    enabled,
  });
};
