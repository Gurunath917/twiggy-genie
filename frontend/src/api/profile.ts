import { apiRequest } from "./client";
import type { ProfileUpdateRequest, UserOut } from "./types";

export function getMeApi(signal?: AbortSignal, token?: string | null): Promise<UserOut> {
  return apiRequest<UserOut>("/api/me", {
    method: "GET",
    auth: true,
    token,
    signal,
  });
}

export function patchMeApi(
  payload: ProfileUpdateRequest,
  signal?: AbortSignal,
): Promise<UserOut> {
  return apiRequest<UserOut>("/api/me", {
    method: "PATCH",
    body: payload,
    auth: true,
    signal,
  });
}
