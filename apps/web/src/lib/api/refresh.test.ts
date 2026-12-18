import { z } from "zod";
import { AuthCoordinationError, authState, emitAuthEvent, subscribeAuthEvents } from "../auth-coordinator";
import { ApiError } from "./errors";
import { request } from "./client";

const schema = z.object({ ok: z.boolean() });
const json = (value: unknown, status = 200) => new Response(JSON.stringify(value), { status });
const required = () => json({ code: "AUTHENTICATION_REQUIRED" }, 401);
const fetchMock = jest.fn<Promise<Response>, Parameters<typeof fetch>>();

beforeEach(() => {
  fetchMock.mockReset();
  global.fetch = fetchMock;
  Object.defineProperty(globalThis, "navigator", { configurable: true, value: {
    locks: { request: (_name: string, _options: unknown, work: () => Promise<unknown>) => work() },
  } });
  emitAuthEvent("signed-out");
  emitAuthEvent("signed-in");
});

it.each([
  [401, "Unauthorized"], [401, "{}"], [401, '{"code":"INVALID_CREDENTIALS"}'],
  [403, '{"code":"AUTHENTICATION_REQUIRED"}'], [429, "{}"], [503, "{}"],
])("never refreshes status %s outside the explicit contract", async (status, body) => {
  fetchMock.mockResolvedValueOnce(new Response(body, { status }));
  await expect(request("/api/example", schema, { expectedUserId: "current-user" })).rejects.toBeInstanceOf(ApiError);
  expect(fetchMock).toHaveBeenCalledTimes(1);
});

it("coalesces simultaneous failures and retries each request once after confirmed rotation", async () => {
  let refreshed = false;
  fetchMock.mockImplementation(async input => {
    const path = new URL(String(input)).pathname;
    if (path === "/auth/csrf") return json({ token: "masked", headerName: "X-XSRF-TOKEN" });
    if (path === "/auth/refresh") { refreshed = true; return new Response(null, { status: 204 }); }
    if (path === "/api/me" && refreshed) return json({ id: "current-user" });
    return refreshed ? json({ ok: true }) : required();
  });
  await expect(Promise.all([request("/api/a", schema, { expectedUserId: "current-user" }), request("/api/b", schema, { expectedUserId: "current-user" })]))
    .resolves.toEqual([{ ok: true }, { ok: true }]);
  const paths = fetchMock.mock.calls.map(([url]) => new URL(String(url)).pathname);
  expect(paths.filter(path => path === "/auth/refresh")).toHaveLength(1);
  expect(paths.filter(path => path === "/api/a")).toHaveLength(2);
  expect(paths.filter(path => path === "/api/b")).toHaveLength(2);
  expect(fetchMock.mock.calls.every(([, options]) => options?.credentials === "include")).toBe(true);
});

it("does not rotate after a probe with an unrelated 401", async () => {
  fetchMock.mockResolvedValueOnce(required()).mockResolvedValueOnce(json({ code: "OTHER" }, 401));
  await expect(request("/api/a", schema, { expectedUserId: "current-user" })).rejects.toBeInstanceOf(ApiError);
  expect(fetchMock).toHaveBeenCalledTimes(2);
  expect(authState().signedOut).toBe(true);
});

it("requires reauthentication without Web Locks and never sends a refresh or replay", async () => {
  Object.defineProperty(globalThis, "navigator", { configurable: true, value: {} });
  const listener = jest.fn();
  const unsubscribe = subscribeAuthEvents(listener);
  try {
    fetchMock.mockImplementation(async () => required());
    const results = await Promise.allSettled([request("/api/a", schema, { expectedUserId: "current-user" }), request("/api/b", schema, { expectedUserId: "current-user" })]);
    expect(results).toEqual([
      { status: "rejected", reason: expect.any(AuthCoordinationError) },
      { status: "rejected", reason: expect.any(AuthCoordinationError) },
    ]);
    expect(authState().signedOut).toBe(true);
    expect(listener.mock.calls).toEqual([["signed-out"]]);
    await expect(request("/api/c", schema, { expectedUserId: "current-user" })).rejects.toBeInstanceOf(ApiError);
    expect(fetchMock.mock.calls.map(([url]) => new URL(String(url)).pathname)).toEqual(["/api/a", "/api/b"]);
  } finally { unsubscribe(); }
});

it.each(["signed-in", "signed-out"] as const)("does not refresh or replay a mutation after %s while waiting for the lock", async event => {
  let started!: () => void;
  let release!: () => void;
  const waiting = new Promise<void>(resolve => { started = resolve; });
  const gate = new Promise<void>(resolve => { release = resolve; });
  Object.defineProperty(globalThis, "navigator", { configurable: true, value: {
    locks: { request: async (_name: string, _options: unknown, work: () => Promise<unknown>) => {
      started();
      await gate;
      return work();
    } },
  } });
  fetchMock.mockResolvedValueOnce(json({ token: "masked", headerName: "X-XSRF-TOKEN" }))
    .mockResolvedValueOnce(required());
  const pending = request("/api/a", schema, { method: "POST", expectedUserId: "current-user", body: "{}" });
  await waiting;
  emitAuthEvent(event);
  release();
  await expect(pending).rejects.toBeInstanceOf(ApiError);
  expect(authState().signedOut).toBe(event === "signed-out");
  expect(fetchMock.mock.calls.map(([url]) => new URL(String(url)).pathname)).toEqual(["/auth/csrf", "/api/a"]);
});

it("keeps the UI account on refresh replay even if cookies changed after the successful probe", async () => {
  fetchMock
    .mockResolvedValueOnce(json({ token: "owner-a-token", headerName: "X-XSRF-TOKEN" }))
    .mockResolvedValueOnce(required())
    .mockResolvedValueOnce(json({ id: "owner-a" }))
    .mockResolvedValueOnce(json({ code: "AUTH_IDENTITY_MISMATCH" }, 403));
  await expect(request("/api/a", schema, { method: "POST", expectedUserId: "owner-a", body: "{}" }))
    .rejects.toMatchObject({ name: "AuthIdentityChangedError" });
  expect(fetchMock.mock.calls.map(([url]) => new URL(String(url)).pathname)).toEqual([
    "/auth/csrf", "/api/a", "/api/me", "/api/a",
  ]);
  for (const index of [1, 3]) {
    expect(new Headers(fetchMock.mock.calls[index]?.[1]?.headers).get("X-Expected-User-Id")).toBe("owner-a");
  }
});

it("retains the expected account after actual refresh and fresh CSRF issuance", async () => {
  fetchMock
    .mockResolvedValueOnce(json({ token: "old", headerName: "X-XSRF-TOKEN" }))
    .mockResolvedValueOnce(required()).mockResolvedValueOnce(required())
    .mockResolvedValueOnce(json({ token: "refresh", headerName: "X-XSRF-TOKEN" }))
    .mockResolvedValueOnce(new Response(null, { status: 204 }))
    .mockResolvedValueOnce(json({ id: "owner-a" }))
    .mockResolvedValueOnce(json({ ok: true }));
  await expect(request("/api/a", schema, { method: "POST", expectedUserId: "owner-a", body: "{}" }))
    .resolves.toEqual({ ok: true });
  for (const index of [1, 6]) {
    expect(new Headers(fetchMock.mock.calls[index]?.[1]?.headers).get("X-Expected-User-Id")).toBe("owner-a");
  }
});

it("rejects a switched-account GET after the refresh probe and keeps A on the replay", async () => {
  fetchMock.mockResolvedValueOnce(required())
    .mockResolvedValueOnce(json({ id: "owner-a" }))
    .mockResolvedValueOnce(json({ code: "AUTH_IDENTITY_MISMATCH" }, 403));
  await expect(request("/api/a", schema, { expectedUserId: "owner-a" }))
    .rejects.toMatchObject({ name: "AuthIdentityChangedError" });
  expect(fetchMock.mock.calls.map(([url]) => new URL(String(url)).pathname)).toEqual([
    "/api/a", "/api/me", "/api/a",
  ]);
  for (const index of [0, 2]) {
    expect(new Headers(fetchMock.mock.calls[index]?.[1]?.headers).get("X-Expected-User-Id")).toBe("owner-a");
  }
  expect(new Headers(fetchMock.mock.calls[1]?.[1]?.headers).has("X-Expected-User-Id")).toBe(false);
});

it("never retries an ambiguous refresh and discards later protected work", async () => {
  fetchMock.mockResolvedValueOnce(required()).mockResolvedValueOnce(required())
    .mockResolvedValueOnce(json({ token: "masked", headerName: "X-XSRF-TOKEN" }))
    .mockRejectedValueOnce(new TypeError("Network failure"));
  await expect(request("/api/a", schema, { expectedUserId: "current-user" })).rejects.toThrow();
  await expect(request("/api/b", schema, { expectedUserId: "current-user" })).rejects.toThrow();
  expect(fetchMock).toHaveBeenCalledTimes(4);
  expect(authState().signedOut).toBe(true);
});

it("does not refresh again when the single replay fails", async () => {
  fetchMock.mockResolvedValueOnce(required()).mockResolvedValueOnce(required())
    .mockResolvedValueOnce(json({ token: "masked", headerName: "X-XSRF-TOKEN" }))
    .mockResolvedValueOnce(new Response(null, { status: 204 }))
    .mockResolvedValueOnce(json({ id: "current-user" })).mockResolvedValueOnce(required());
  await expect(request("/api/a", schema, { expectedUserId: "current-user" })).rejects.toBeInstanceOf(ApiError);
  expect(fetchMock).toHaveBeenCalledTimes(6);
});

it("shares the one replay budget with CSRF recovery", async () => {
  fetchMock.mockResolvedValueOnce(json({ token: "old", headerName: "X-XSRF-TOKEN" }))
    .mockResolvedValueOnce(json({ code: "CSRF_INVALID" }, 403))
    .mockResolvedValueOnce(json({ token: "new", headerName: "X-XSRF-TOKEN" }))
    .mockResolvedValueOnce(required());
  await expect(request("/api/a", schema, { method: "POST", expectedUserId: "current-user", body: "{}" })).rejects.toBeInstanceOf(ApiError);
  expect(fetchMock).toHaveBeenCalledTimes(4);
});

it.each(["login", "register", "refresh", "logout", "logout-all", "csrf", "email/verify", "password/reset", "password/forgot"])
("excludes /auth/%s from automatic refresh", async operation => {
  fetchMock.mockResolvedValueOnce(required());
  await expect(request(`/auth/${operation}`, schema)).rejects.toBeInstanceOf(ApiError);
  expect(fetchMock).toHaveBeenCalledTimes(1);
});

it("discards a late response after another account signs in", async () => {
  let finish!: (response: Response) => void;
  fetchMock.mockReturnValueOnce(new Promise(resolve => { finish = resolve; }));
  const pending = request("/api/a", schema, { expectedUserId: "current-user" });
  emitAuthEvent("signed-in");
  finish(json({ ok: true }));
  await expect(pending).rejects.toBeInstanceOf(ApiError);
  expect(fetchMock).toHaveBeenCalledTimes(1);
});
