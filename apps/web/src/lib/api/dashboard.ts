import { request } from "./client";
import {
  dashboardApplicationModulePageSchema,
  dashboardInterviewModulePageSchema,
  dashboardSummarySchema,
} from "./schemas";
import {
  DashboardApplicationModulePage,
  DashboardInterviewModulePage,
  DashboardSummary,
} from "./types";

export const getDashboardSummary = (expectedUserId: string): Promise<DashboardSummary> => {
  return request<DashboardSummary>("/api/dashboard/summary", dashboardSummarySchema, { expectedUserId });
};

export const getDashboardApplicationsToFollowUp = (
  offset: number,
  expectedUserId: string,
): Promise<DashboardApplicationModulePage> =>
  request(
    `/api/dashboard/applications-to-follow-up?offset=${offset}`,
    dashboardApplicationModulePageSchema,
    { expectedUserId },
  );

export const getDashboardUpcomingInterviews = (
  offset: number,
  expectedUserId: string,
): Promise<DashboardInterviewModulePage> =>
  request(
    `/api/dashboard/upcoming-interviews?offset=${offset}`,
    dashboardInterviewModulePageSchema,
    { expectedUserId },
  );

export const getDashboardInterviewsToFollowUp = (
  offset: number,
  expectedUserId: string,
): Promise<DashboardInterviewModulePage> =>
  request(
    `/api/dashboard/interviews-to-follow-up?offset=${offset}`,
    dashboardInterviewModulePageSchema,
    { expectedUserId },
  );
