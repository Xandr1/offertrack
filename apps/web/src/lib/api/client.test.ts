import { z } from "zod";
import { authState, emitAuthEvent } from "../auth-coordinator";
import { login, logout, logoutAll, resendVerificationEmail } from "./auth";
import { ApiError } from "./errors";
import { clearCsrfToken, request } from "./client";

const fetchMock = jest.fn<Promise<Response>, Parameters<typeof fetch>>();

const jsonResponse = (body: unknown, status = 200): Response =>
  new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });

const emptyResponse = (status = 204): Response => new Response(null, { status });

const requestHeaders = (callIndex: number): Headers => {
  const options = fetchMock.mock.calls[callIndex]?.[1];
  return new Headers(options?.headers);
};

describe("API client CSRF handling", () => {
  beforeAll(() => {
    Object.defineProperty(globalThis, "navigator", { configurable: true, value: {
      locks: { request: async (_name: string, _options: unknown, work: () => Promise<unknown>) => work() },
    } });
    Object.defineProperty(globalThis, "fetch", {
      configurable: true,
      value: fetchMock,
      writable: true,
    });
  });

  beforeEach(() => {
    fetchMock.mockReset();
    clearCsrfToken();
    emitAuthEvent("signed-out");
    emitAuthEvent("signed-in");
  });

  it("exposes the retry delay from the final resend response after CSRF replay", async () => {
    const limited = jsonResponse({ code: "RATE_LIMITED" }, 429);
    limited.headers.set("Retry-After", "137");
    fetchMock
      .mockResolvedValueOnce(jsonResponse({ token: "old", headerName: "X-XSRF-TOKEN" }))
      .mockResolvedValueOnce(jsonResponse({ code: "CSRF_INVALID" }, 403))
      .mockResolvedValueOnce(jsonResponse({ token: "new", headerName: "X-XSRF-TOKEN" }))
      .mockResolvedValueOnce(limited);
    await expect(resendVerificationEmail({ email: "person@example.invalid" }))
      .rejects.toMatchObject({ status: 429, retryAfter: "137" });
    expect(fetchMock).toHaveBeenCalledTimes(4);
  });

  it("does not send an A mutation when the identity changes during its CSRF request", async () => {
    let finish!: (response: Response) => void;
    fetchMock.mockImplementationOnce(() => new Promise(resolve => { finish = resolve; }));
    const pending = request("/api/applications", z.unknown(), {
      method: "POST", expectedUserId: "owner-a", body: JSON.stringify({ marker: "private application A" }),
    });
    emitAuthEvent("signed-out");
    emitAuthEvent("signed-in");
    finish(jsonResponse({ token: "old-token", headerName: "X-XSRF-TOKEN" }));
    await expect(pending).rejects.toMatchObject({ status: 401 });
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("does not replay an old mutation after a late CSRF rejection", async () => {
    let rejectOld!: (response: Response) => void;
    let sent!: () => void;
    const issued = new Promise<void>(resolve => { sent = resolve; });
    fetchMock
      .mockResolvedValueOnce(jsonResponse({ token: "old-token", headerName: "X-XSRF-TOKEN" }))
      .mockImplementationOnce(() => new Promise(resolve => { rejectOld = resolve; sent(); }));
    const pending = request("/api/applications", z.unknown(), {
      method: "POST", expectedUserId: "owner-a", body: JSON.stringify({ marker: "private application A" }),
    });
    await issued;
    emitAuthEvent("signed-out");
    emitAuthEvent("signed-in");
    rejectOld(jsonResponse({ code: "CSRF_INVALID" }, 403));
    await expect(pending).rejects.toMatchObject({ status: 401 });
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("sends the original UI account even when the first CSRF token is already B's", async () => {
    fetchMock
      .mockResolvedValueOnce(jsonResponse({ token: "owner-b-token", headerName: "X-XSRF-TOKEN" }))
      .mockResolvedValueOnce(jsonResponse({ code: "AUTH_IDENTITY_MISMATCH" }, 403));
    const generation = authState().generation;
    await expect(request("/api/applications", z.unknown(), {
      method: "POST", expectedUserId: "owner-a", body: JSON.stringify({ marker: "private application A" }),
      headers: { "X-Expected-User-Id": "owner-b" },
    })).rejects.toMatchObject({ name: "AuthIdentityChangedError", status: 401 });
    expect(authState().generation).toBe(generation + 1);
    expect(authState().signedOut).toBe(false);
    expect(requestHeaders(1).get("X-XSRF-TOKEN")).toBe("owner-b-token");
    expect(requestHeaders(1).get("X-Expected-User-Id")).toBe("owner-a");
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("keeps the original UI account on CSRF replay when cookies change without an auth event", async () => {
    fetchMock
      .mockResolvedValueOnce(jsonResponse({ token: "owner-a-token", headerName: "X-XSRF-TOKEN" }))
      .mockResolvedValueOnce(jsonResponse({ code: "CSRF_INVALID" }, 403))
      .mockResolvedValueOnce(jsonResponse({ token: "owner-b-token", headerName: "X-XSRF-TOKEN" }))
      .mockResolvedValueOnce(jsonResponse({ code: "AUTH_IDENTITY_MISMATCH" }, 403));
    await expect(request("/api/applications", z.unknown(), {
      method: "POST", expectedUserId: "owner-a", body: "{}",
    })).rejects.toMatchObject({ name: "AuthIdentityChangedError", status: 401 });
    expect(requestHeaders(1).get("X-Expected-User-Id")).toBe("owner-a");
    expect(requestHeaders(3).get("X-Expected-User-Id")).toBe("owner-a");
    expect(requestHeaders(3).get("X-XSRF-TOKEN")).toBe("owner-b-token");
    expect(fetchMock).toHaveBeenCalledTimes(4);
  });

  it("fails closed before fetching CSRF if the UI account is missing", async () => {
    await expect(request("/api/applications", z.unknown(), {
      method: "POST", headers: { "X-Expected-User-Id": "owner-b" },
    })).rejects.toMatchObject({ name: "AuthIdentityChangedError" });
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("rejects a stale UI account even if a later /api/me already observed B", async () => {
    fetchMock.mockResolvedValueOnce(jsonResponse({ id: "owner-b" }));
    await request("/api/me", z.object({ id: z.string() }));
    await expect(request("/api/applications", z.unknown(), {
      method: "POST", expectedUserId: "owner-a",
    })).rejects.toMatchObject({ name: "AuthIdentityChangedError" });
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("binds logout-all to the UI account even if cookies change after freshness probe", async () => {
    fetchMock
      .mockResolvedValueOnce(jsonResponse({ id: "owner-a" }))
      .mockResolvedValueOnce(jsonResponse({ token: "owner-b-token", headerName: "X-XSRF-TOKEN" }))
      .mockResolvedValueOnce(jsonResponse({ code: "AUTH_IDENTITY_MISMATCH" }, 403));
    await expect(logoutAll("owner-a")).rejects.toMatchObject({ name: "AuthIdentityChangedError" });
    expect(requestHeaders(2).get("X-Expected-User-Id")).toBe("owner-a");
    expect(fetchMock).toHaveBeenCalledTimes(3);
  });

  it("does not fetch or send a CSRF token for GET", async () => {
    fetchMock.mockResolvedValueOnce(jsonResponse({ ok: true }));

    await expect(
      request("/api/example", z.object({ ok: z.boolean() }), { expectedUserId: "owner-a" }),
    ).resolves.toEqual({ ok: true });

    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(fetchMock.mock.calls[0]?.[0]).toBe(
      "http://localhost:8080/api/example",
    );
    expect(requestHeaders(0).has("X-XSRF-TOKEN")).toBe(false);
    expect(requestHeaders(0).get("X-Expected-User-Id")).toBe("owner-a");
  });

  it("fails closed on a silent cookie switch during a protected read and revalidates the new session", async () => {
    fetchMock.mockResolvedValueOnce(jsonResponse({ id: "owner-a" }))
      .mockResolvedValueOnce(jsonResponse({ code: "AUTH_IDENTITY_MISMATCH" }, 403))
      .mockResolvedValueOnce(jsonResponse({ id: "owner-b" }))
      .mockResolvedValueOnce(jsonResponse({ marker: "B" }));
    const me = z.object({ id: z.string() });
    await request("/api/me", me);
    const generation = authState().generation;
    await expect(request("/api/settings", z.unknown(), { expectedUserId: "owner-a" }))
      .rejects.toMatchObject({ name: "AuthIdentityChangedError" });
    expect(authState().generation).toBe(generation + 1);
    expect(requestHeaders(1).get("X-Expected-User-Id")).toBe("owner-a");
    await expect(request("/api/me", me)).resolves.toEqual({ id: "owner-b" });
    expect(requestHeaders(2).has("X-Expected-User-Id")).toBe(false);
    await expect(request("/api/settings", z.unknown(), { expectedUserId: "owner-b" }))
      .resolves.toEqual({ marker: "B" });
    expect(requestHeaders(3).get("X-Expected-User-Id")).toBe("owner-b");
  });

  it("rejects reads without the mounted account and discards a changed /api/me response", async () => {
    await expect(request("/api/settings", z.unknown())).rejects.toMatchObject({ name: "AuthIdentityChangedError" });
    expect(fetchMock).not.toHaveBeenCalled();
    const me = z.object({ id: z.string() });
    fetchMock.mockResolvedValueOnce(jsonResponse({ id: "owner-a" }))
      .mockResolvedValueOnce(jsonResponse({ id: "owner-b" }))
      .mockResolvedValueOnce(jsonResponse({ id: "owner-b" }));
    await request("/api/me", me);
    await expect(request("/api/me", me)).rejects.toMatchObject({ name: "AuthIdentityChangedError" });
    await expect(request("/api/me", me)).resolves.toEqual({ id: "owner-b" });
  });

  it("lazily obtains and sends the masked token for POST", async () => {
    fetchMock
      .mockResolvedValueOnce(
        jsonResponse({ token: "masked-token", headerName: "X-XSRF-TOKEN" }),
      )
      .mockResolvedValueOnce(jsonResponse({ ok: true }));

    await request("/api/example", z.object({ ok: z.boolean() }), {
      method: "POST", expectedUserId: "owner-a",
      body: JSON.stringify({ value: 1 }),
    });

    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(fetchMock.mock.calls[0]?.[0]).toBe(
      "http://localhost:8080/auth/csrf",
    );
    expect(requestHeaders(1).get("X-XSRF-TOKEN")).toBe("masked-token");
    expect(requestHeaders(1).get("X-Expected-User-Id")).toBe("owner-a");
  });

  it("coalesces parallel token requests", async () => {
    fetchMock
      .mockResolvedValueOnce(
        jsonResponse({ token: "shared-token", headerName: "X-XSRF-TOKEN" }),
      )
      .mockImplementation(() => Promise.resolve(jsonResponse({ ok: true })));

    await Promise.all([
      request("/api/one", z.object({ ok: z.boolean() }), { method: "POST", expectedUserId: "owner-a" }),
      request("/api/two", z.object({ ok: z.boolean() }), { method: "POST", expectedUserId: "owner-a" }),
    ]);

    const csrfCalls = fetchMock.mock.calls.filter(([url]) =>
      String(url).endsWith("/auth/csrf"),
    );
    expect(csrfCalls).toHaveLength(1);
    expect(requestHeaders(1).get("X-XSRF-TOKEN")).toBe("shared-token");
    expect(requestHeaders(2).get("X-XSRF-TOKEN")).toBe("shared-token");
  });

  it("refreshes and retries replayable JSON exactly once for CSRF_INVALID", async () => {
    fetchMock
      .mockResolvedValueOnce(
        jsonResponse({ token: "stale-token", headerName: "X-XSRF-TOKEN" }),
      )
      .mockResolvedValueOnce(
        jsonResponse(
          { code: "CSRF_INVALID", message: "Security token is invalid." },
          403,
        ),
      )
      .mockResolvedValueOnce(
        jsonResponse({ token: "fresh-token", headerName: "X-XSRF-TOKEN" }),
      )
      .mockResolvedValueOnce(jsonResponse({ ok: true }));

    await expect(
      request("/api/example", z.object({ ok: z.boolean() }), {
        method: "PATCH", expectedUserId: "owner-a",
        body: JSON.stringify({ value: 1 }),
      }),
    ).resolves.toEqual({ ok: true });

    expect(fetchMock).toHaveBeenCalledTimes(4);
    expect(requestHeaders(1).get("X-XSRF-TOKEN")).toBe("stale-token");
    expect(requestHeaders(3).get("X-XSRF-TOKEN")).toBe("fresh-token");
    expect(requestHeaders(1).get("X-Expected-User-Id")).toBe("owner-a");
    expect(requestHeaders(3).get("X-Expected-User-Id")).toBe("owner-a");
  });

  it("coalesces a parallel CSRF_INVALID refresh", async () => {
    const invalidResponse = () =>
      jsonResponse(
        { code: "CSRF_INVALID", message: "Security token is invalid." },
        403,
      );

    fetchMock
      .mockResolvedValueOnce(
        jsonResponse({ token: "stale-token", headerName: "X-XSRF-TOKEN" }),
      )
      .mockResolvedValueOnce(invalidResponse())
      .mockResolvedValueOnce(invalidResponse())
      .mockResolvedValueOnce(
        jsonResponse({ token: "fresh-token", headerName: "X-XSRF-TOKEN" }),
      )
      .mockImplementation(() => Promise.resolve(jsonResponse({ ok: true })));

    await Promise.all([
      request("/api/one", z.object({ ok: z.boolean() }), { method: "POST", expectedUserId: "owner-a" }),
      request("/api/two", z.object({ ok: z.boolean() }), { method: "POST", expectedUserId: "owner-a" }),
    ]);

    const csrfCalls = fetchMock.mock.calls.filter(([url]) =>
      String(url).endsWith("/auth/csrf"),
    );
    expect(csrfCalls).toHaveLength(2);
    expect(fetchMock).toHaveBeenCalledTimes(6);
    expect(requestHeaders(4).get("X-XSRF-TOKEN")).toBe("fresh-token");
    expect(requestHeaders(5).get("X-XSRF-TOKEN")).toBe("fresh-token");
  });

  it("does not retry an ordinary 403", async () => {
    fetchMock
      .mockResolvedValueOnce(
        jsonResponse({ token: "masked-token", headerName: "X-XSRF-TOKEN" }),
      )
      .mockResolvedValueOnce(
        jsonResponse({ code: "FORBIDDEN", message: "Forbidden" }, 403),
      );

    await expect(
      request("/api/example", z.unknown(), { method: "POST", expectedUserId: "owner-a" }),
    ).rejects.toBeInstanceOf(ApiError);
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("clears stale state but does not replay a stream body", async () => {
    fetchMock
      .mockResolvedValueOnce(
        jsonResponse({ token: "masked-token", headerName: "X-XSRF-TOKEN" }),
      )
      .mockResolvedValueOnce(
        jsonResponse(
          { code: "CSRF_INVALID", message: "Security token is invalid." },
          403,
        ),
      );

    await expect(
      request("/api/example", z.unknown(), {
        method: "POST", expectedUserId: "owner-a",
        body: new ReadableStream(),
      }),
    ).rejects.toBeInstanceOf(ApiError);
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("does not replay an explicit non-JSON string body", async () => {
    fetchMock
      .mockResolvedValueOnce(
        jsonResponse({ token: "masked-token", headerName: "X-XSRF-TOKEN" }),
      )
      .mockResolvedValueOnce(
        jsonResponse(
          { code: "CSRF_INVALID", message: "Security token is invalid." },
          403,
        ),
      );

    await expect(
      request("/api/example", z.unknown(), {
        method: "POST", expectedUserId: "owner-a",
        headers: { "Content-Type": "text/plain" },
        body: "not-json",
      }),
    ).rejects.toBeInstanceOf(ApiError);
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("clears the in-memory token after successful login and logout", async () => {
    fetchMock
      .mockResolvedValueOnce(
        jsonResponse({ token: "before-login", headerName: "X-XSRF-TOKEN" }),
      )
      .mockResolvedValueOnce(
        jsonResponse({
          user: {
            id: "00000000-0000-0000-0000-000000000001",
            email: "e2e@example.com",
            name: null,
          },
        }),
      )
      .mockResolvedValueOnce(
        jsonResponse({ token: "before-logout", headerName: "X-XSRF-TOKEN" }),
      )
      .mockResolvedValueOnce(emptyResponse());

    await login({ email: "e2e@example.com", password: "test-password" });
    await logout();

    expect(fetchMock).toHaveBeenCalledTimes(4);
    expect(requestHeaders(1).get("X-XSRF-TOKEN")).toBe("before-login");
    expect(requestHeaders(3).get("X-XSRF-TOKEN")).toBe("before-logout");
  });
});
