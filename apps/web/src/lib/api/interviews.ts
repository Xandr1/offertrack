import { request } from "./client";
import { applicationInterviewSchema, applicationInterviewsSchema } from "./schemas";
import {
  ApplicationInterview,
  UpdateInterviewStatusRequest,
} from "./types";

export const listApplicationInterviews = (
  applicationId: string,
  expectedUserId: string,
): Promise<ApplicationInterview[]> => {
  return request<ApplicationInterview[]>(
    `/api/applications/${applicationId}/interviews`,
    applicationInterviewsSchema,
    { expectedUserId },
  );
};

export const updateApplicationInterviewStatus = (
  applicationId: string,
  interviewId: string,
  status: UpdateInterviewStatusRequest["status"],
  expectedUserId: string,
): Promise<ApplicationInterview> => {
  const payload: UpdateInterviewStatusRequest = { status };

  return request<ApplicationInterview>(
    `/api/applications/${applicationId}/interviews/${interviewId}/status`,
    applicationInterviewSchema,
    {
      method: "PATCH",
      expectedUserId,
      body: JSON.stringify(payload),
    },
  );
};

export const markInterviewFollowedUp = (
  applicationId: string,
  interviewId: string,
  expectedUserId: string,
): Promise<ApplicationInterview> => {
  return request<ApplicationInterview>(
    `/api/applications/${applicationId}/interviews/${interviewId}/follow-up`,
    applicationInterviewSchema,
    { method: "PATCH", expectedUserId },
  );
};
