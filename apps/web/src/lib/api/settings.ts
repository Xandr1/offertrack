import { request } from "./client";
import { settingsSchema } from "./schemas";
import { Settings, UpdateSettingsRequest } from "./types";

export const getSettings = (expectedUserId: string): Promise<Settings> => {
  return request<Settings>("/api/settings", settingsSchema, { expectedUserId });
};

export const updateSettings = (
  payload: UpdateSettingsRequest,
  expectedUserId: string,
): Promise<Settings> => {
  return request<Settings>("/api/settings", settingsSchema, {
    body: JSON.stringify(payload),
    method: "PUT",
    expectedUserId,
  });
};
