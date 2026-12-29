import { z } from "zod";
import { authState, emitAuthEvent, withAuthLock, subscribeAuthEvents } from "../auth-coordinator";
import { getPublicApiUrl } from "../web-environment";
import {
  ApiError,
  AuthIdentityChangedError,
  getApiErrorCode,
  NetworkError,
  ResponseValidationError,
} from "./errors";

export const API_URL = getPublicApiUrl();

const CSRF_INVALID_ERROR_CODE = "CSRF_INVALID";
const AUTHENTICATION_REQUIRED = "AUTHENTICATION_REQUIRED";
const EXPECTED_USER_HEADER = "X-Expected-User-Id";
const AUTH_IDENTITY_MISMATCH = "AUTH_IDENTITY_MISMATCH";
let refreshRequest: Promise<void> | null = null;
let observedUserId: string | null = null;
const csrfResponseSchema = z.object({
  token: z.string().min(1),
  headerName: z.literal("X-XSRF-TOKEN"),
});
const unsafeMethods = new Set(["POST", "PUT", "PATCH", "DELETE"]);

let csrfToken: string | null = null;
let csrfTokenRequest: Promise<string> | null = null;
let csrfStateVersion = 0;

export const clearCsrfToken = (): void => {
  csrfStateVersion += 1;
  csrfToken = null;
  csrfTokenRequest = null;
};

const clearCsrfTokenIfCurrent = (usedToken: string | undefined): void => {
  if (usedToken && csrfToken === usedToken) {
    clearCsrfToken();
  }
};

const fetchWithNetworkError = async (
  path: string,
  options: RequestInit,
): Promise<Response> => {
  try {
    return await fetch(`${API_URL}${path}`, {
      ...options,
      credentials: "include",
    });
  } catch {
    throw new NetworkError();
  }
};

const readSuccessfulJson = <T,>(
  response: Response,
  text: string,
  schema: z.ZodType<T>,
): T => {
  if (!response.ok) {
    const retryAfter = response.status === 429 ? response.headers.get("Retry-After") : null;
    throw new ApiError(response.status, text, retryAfter);
  }

  if (!text) {
    return undefined as T;
  }

  let json: unknown;

  try {
    json = JSON.parse(text);
  } catch {
    throw new ResponseValidationError();
  }

  const parsed = schema.safeParse(json);

  if (!parsed.success) {
    throw new ResponseValidationError();
  }

  return parsed.data;
};

const fetchCsrfToken = (): Promise<string> => {
  if (csrfToken) {
    return Promise.resolve(csrfToken);
  }

  if (csrfTokenRequest) {
    return csrfTokenRequest;
  }

  const requestVersion = csrfStateVersion;
  const pendingRequest = (async () => {
    const response = await fetchWithNetworkError("/auth/csrf", {
      method: "GET",
      headers: new Headers({ Accept: "application/json" }),
    });
    const text = await response.text();
    const result = readSuccessfulJson(response, text, csrfResponseSchema);

    if (requestVersion === csrfStateVersion) {
      csrfToken = result.token;
    }

    return result.token;
  })();

  csrfTokenRequest = pendingRequest;
  void pendingRequest.then(
    () => {
      if (csrfTokenRequest === pendingRequest) {
        csrfTokenRequest = null;
      }
    },
    () => {
      if (csrfTokenRequest === pendingRequest) {
        csrfTokenRequest = null;
      }
    },
  );

  return pendingRequest;
};

const buildHeaders = (
  options: RequestInit,
  requestCsrfToken?: string,
  expectedUserId?: string,
): Headers => {
  const headers = new Headers(options.headers);

  if (typeof options.body === "string" && !headers.has("Content-Type")) {
    headers.set("Content-Type", "application/json");
  }

  if (!headers.has("Accept")) {
    headers.set("Accept", "application/json");
  }

  if (requestCsrfToken) {
    headers.set("X-XSRF-TOKEN", requestCsrfToken);
  }

  if (expectedUserId) {
    headers.set(EXPECTED_USER_HEADER, expectedUserId);
  }
  return headers;
};

const performRequest = (
  path: string,
  options: RequestInit,
  requestCsrfToken?: string,
  expectedUserId?: string,
): Promise<Response> => {
  return fetchWithNetworkError(path, {
    ...options,
    headers: buildHeaders(options, requestCsrfToken, expectedUserId),
  });
};

const isJsonMediaType = (contentType: string): boolean => {
  const mediaType = contentType.split(";", 1)[0]?.trim().toLowerCase() ?? "";
  return mediaType === "application/json" || mediaType.endsWith("+json");
};

const isReplayableRequest = (options: RequestInit): boolean => {
  if (options.body == null) {
    return true;
  }

  if (typeof options.body !== "string") {
    return false;
  }

  const contentType = new Headers(options.headers).get("Content-Type");

  // String bodies are JSON by default in this client. Explicit non-JSON
  // strings are not part of OfferTrack's replayable request contract.
  return contentType == null || isJsonMediaType(contentType);
};

export const requiresAuthentication = (error: unknown): error is ApiError =>
  error instanceof ApiError && !(error instanceof AuthIdentityChangedError) && error.status === 401 &&
  getApiErrorCode(error) === AUTHENTICATION_REQUIRED;

const authenticationRequired = (): ApiError =>
  new ApiError(401, JSON.stringify({ status: 401, code: AUTHENTICATION_REQUIRED,
    message: "Please sign in again.", path: "/auth/refresh", timestamp: new Date().toISOString() }));

subscribeAuthEvents(event => {
  if (event !== "refreshed") {
    clearCsrfToken();
    refreshRequest = null;
    if (event === "signed-out") observedUserId = null;
  }
});

const currentUserSchema = z.object({ id: z.string() });

export const probeAuthentication = async (): Promise<string> => {
  const response = await fetchWithNetworkError("/api/me", {
    method: "GET", cache: "no-store", headers: new Headers({ Accept: "application/json" }),
  });
  return readSuccessfulJson(response, await response.text(), currentUserSchema).id;
};

const refreshAuthentication = (expectedGeneration: number, expectedUser: string | null): Promise<void> => {
  if (authState().generation !== expectedGeneration) return Promise.reject(new AuthIdentityChangedError());
  if (authState().signedOut) return Promise.reject(authenticationRequired());
  if (refreshRequest) return refreshRequest;
  const pending = withAuthLock(async () => {
    if (authState().generation !== expectedGeneration) throw new AuthIdentityChangedError();
    if (authState().signedOut) throw authenticationRequired();
    let userId: string;
    try {
      userId = await probeAuthentication();
    } catch (error) {
      if (!requiresAuthentication(error)) throw error;
      clearCsrfToken();
      const token = await fetchCsrfToken();
      if (authState().generation !== expectedGeneration) throw new AuthIdentityChangedError();
      const controller = new AbortController();
      const timeout = setTimeout(() => controller.abort(), 10_000);
      try {
        // Exactly one rotation attempt; never run this through the request interceptor.
        const response = await performRequest("/auth/refresh",
          { method: "POST", signal: controller.signal }, token);
        const text = await response.text();
        if (response.status !== 204) throw new ApiError(response.status, text);
      } finally { clearTimeout(timeout); }
      userId = await probeAuthentication();
      emitAuthEvent("refreshed");
    }
    if (authState().generation !== expectedGeneration) throw new AuthIdentityChangedError();
    if (expectedUser && userId !== expectedUser) {
      observedUserId = userId;
      emitAuthEvent("signed-in");
      throw new AuthIdentityChangedError();
    }
    observedUserId = userId;
  }, true).catch(error => {
    // A concurrent account change already owns the new state; never log that account out.
    if (authState().generation === expectedGeneration) emitAuthEvent("signed-out");
    throw error;
  });
  refreshRequest = pending;
  void pending.then(() => { if (refreshRequest === pending) refreshRequest = null; },
    () => { if (refreshRequest === pending) refreshRequest = null; });
  return pending;
};

/** Used by logout-all: its request itself is excluded from automatic refresh. */
export const ensureFreshAuthentication = async (expectedUserId: string): Promise<void> => {
  if (!expectedUserId) throw new AuthIdentityChangedError();
  const generation = authState().generation;
  try {
    const currentUserId = await probeAuthentication();
    if (authState().generation !== generation) throw new AuthIdentityChangedError();
    if (currentUserId !== expectedUserId) {
      observedUserId = currentUserId;
      emitAuthEvent("signed-in");
      throw new AuthIdentityChangedError();
    }
  } catch (error) {
    if (!requiresAuthentication(error)) throw error;
    await refreshAuthentication(generation, expectedUserId);
  }
};

export const request = async <T,>(
  path: string,
  schema: z.ZodType<T>,
  { expectedUserId, ...options }: RequestInit & { expectedUserId?: string } = {},
  allowRefresh = true,
): Promise<T> => {
  const state = authState();
  const protectedRequest = !path.startsWith("/auth/") && !path.startsWith("/oauth2/") && !path.startsWith("/login/oauth2/");
  const method = (options.method ?? "GET").toUpperCase();
  const isUnsafe = unsafeMethods.has(method);
  const accountBoundRequest = (protectedRequest && (path !== "/api/me" || isUnsafe)) ||
    (isUnsafe && path === "/auth/logout-all");
  // The account comes from the mounted UI, and remains fixed through all retries.
  const expectedUser = accountBoundRequest ? expectedUserId ?? null : observedUserId;
  const requestAccount = accountBoundRequest ? expectedUserId : undefined;
  if (accountBoundRequest && (!requestAccount || (observedUserId !== null && observedUserId !== requestAccount))) {
    throw new AuthIdentityChangedError();
  }
  const assertCurrentIdentity = () => {
    if (!protectedRequest && !accountBoundRequest) return;
    if (authState().generation !== state.generation) throw new AuthIdentityChangedError();
    if (authState().signedOut) throw authenticationRequired();
  };
  assertCurrentIdentity();
  let retried = false;
  const requestCsrfToken = isUnsafe ? await fetchCsrfToken() : undefined;
  assertCurrentIdentity();
  let response = await performRequest(path, options, requestCsrfToken, requestAccount);
  let text = await response.text();
  assertCurrentIdentity();

  if (!response.ok && isUnsafe) {
    const error = new ApiError(response.status, text);

    if (error.status === 403 && getApiErrorCode(error) === CSRF_INVALID_ERROR_CODE) {
      // A parallel request may already be refreshing this token. Only the
      // request that still owns the stale cached value invalidates state.
      clearCsrfTokenIfCurrent(requestCsrfToken);

      if (isReplayableRequest(options)) {
        retried = true;
        const replay = async () => {
          assertCurrentIdentity();
          const refreshedToken = await fetchCsrfToken();
          assertCurrentIdentity();
          return performRequest(path, options, refreshedToken, requestAccount);
        };
        response = protectedRequest
          ? await withAuthLock(replay, true) : await replay();
        text = await response.text();
      }
    }
  }

  if (allowRefresh && protectedRequest && !retried && isReplayableRequest(options) &&
      !response.ok && requiresAuthentication(new ApiError(response.status, text))) {
    await refreshAuthentication(state.generation, expectedUser);
    assertCurrentIdentity();
    const retryToken = isUnsafe ? await fetchCsrfToken() : undefined;
    assertCurrentIdentity();
    response = await performRequest(path, options, retryToken, requestAccount);
    text = await response.text();
  }
  assertCurrentIdentity();
  if (accountBoundRequest && response.status === 403 &&
      getApiErrorCode(new ApiError(response.status, text)) === AUTH_IDENTITY_MISMATCH) {
    observedUserId = null;
    emitAuthEvent("signed-in");
    throw new AuthIdentityChangedError();
  }
  const result = readSuccessfulJson(response, text, schema);
  if (path === "/api/me") {
    const current = currentUserSchema.safeParse(result);
    if (current.success) {
      const changed = observedUserId !== null && observedUserId !== current.data.id;
      observedUserId = current.data.id;
      if (changed) {
        emitAuthEvent("signed-in");
        throw new AuthIdentityChangedError();
      }
    }
  }
  return result;
};
