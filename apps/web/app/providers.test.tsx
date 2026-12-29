/** @jest-environment jsdom */
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { useQuery, useQueryClient, type QueryClient } from "@tanstack/react-query";
import { emitAuthEvent } from "@/lib/auth-coordinator";
import { queryKeys } from "@/lib/query-keys";
import { z } from "zod";
import { request } from "@/lib/api/client";
import { useFreshAuthSession } from "@/lib/auth/use-fresh-auth-session";
import { Providers } from "./providers";

jest.mock("next/navigation", () => ({ usePathname: () => location.pathname }));

test("late mutations and drafts from A cannot repopulate B's cache after an identity change", () => {
  let current!: QueryClient;
  function ObserveClient() {
    current = useQueryClient();
    return <span>Session</span>;
  }
  render(<Providers><ObserveClient /></Providers>);
  expect(screen.getByText("Session")).toBeTruthy();
  const previous = current;
  const draftKey = queryKeys.applications.aiDraft("https://example.invalid/job");
  previous.setQueryData(draftKey, { marker: "A private draft" });
  act(() => { emitAuthEvent("signed-out"); emitAuthEvent("signed-in"); });
  expect(current).not.toBe(previous);
  // A delayed optimistic rollback still holds its old client reference.
  previous.setQueryData(queryKeys.applications.board(), { marker: "A private rollback" });
  expect(current.getQueryData(draftKey)).toBeUndefined();
  expect(current.getQueryData(queryKeys.applications.board())).toBeUndefined();
});

test("a silent cookie switch rejects a read, revalidates the session and fences delayed data from the old cache", async () => {
  emitAuthEvent("signed-out");
  emitAuthEvent("signed-in");
  let browserUser = "owner-a";
  let current!: QueryClient;
  let finishDelayed!: (response: Response) => void;
  let delayedRequest!: Promise<unknown>;
  const rendered: string[] = [];
  const markerSchema = z.object({ marker: z.string() });
  const reply = (body: unknown, status = 200) =>
    ({ ok: status === 200, status, text: async () => JSON.stringify(body) }) as Response;
  const fetchMock = jest.fn(async (input: RequestInfo | URL, options?: RequestInit) => {
    const path = new URL(String(input)).pathname;
    if (path === "/api/me") {
      return reply({ id: browserUser, email: browserUser + "@example.invalid", name: null });
    }
    const expected = new Headers(options?.headers).get("X-Expected-User-Id");
    if (expected !== browserUser) return reply({ code: "AUTH_IDENTITY_MISMATCH" }, 403);
    if (path === "/api/applications/slow") {
      return new Promise<Response>(resolve => { finishDelayed = resolve; });
    }
    return reply({ marker: browserUser });
  });
  const originalFetch = global.fetch;
  global.fetch = fetchMock;

  function AccountData({ userId }: { userId: string }) {
    const settings = useQuery({
      queryKey: queryKeys.settings,
      queryFn: () => request("/api/settings", markerSchema, { expectedUserId: userId }),
    });
    if (settings.data) rendered.push(userId + ":" + settings.data.marker);
    return <>
      <span>{userId}:{settings.data?.marker ?? "loading"}</span>
      <button onClick={() => void settings.refetch()}>Read again</button>
    </>;
  }
  function ObserveSession() {
    current = useQueryClient();
    const session = useFreshAuthSession();
    return session.status === "authenticated" ? <AccountData userId={session.user.id} /> : null;
  }

  try {
    render(<Providers><ObserveSession /></Providers>);
    await screen.findByText("owner-a:owner-a");
    const previous = current;
    const delayedKey = queryKeys.applications.detail("slow");
    const query = previous.fetchQuery({
      queryKey: delayedKey,
      queryFn: () => {
        delayedRequest = request("/api/applications/slow", markerSchema, { expectedUserId: "owner-a" });
        return delayedRequest;
      },
    }).catch(() => undefined);
    await waitFor(() => expect(finishDelayed).toBeDefined());
    browserUser = "owner-b";
    fireEvent.click(screen.getByText("Read again"));
    await screen.findByText("owner-b:owner-b");
    expect(current).not.toBe(previous);
    expect(previous.getQueryData(queryKeys.settings)).toBeUndefined();
    await act(async () => {
      finishDelayed(reply({ marker: "late A" }));
      await expect(delayedRequest).rejects.toMatchObject({ name: "AuthIdentityChangedError" });
      await query;
    });
    expect(current.getQueryData(queryKeys.settings)).toEqual({ marker: "owner-b" });
    expect(current.getQueryData(delayedKey)).toBeUndefined();
    expect(previous.getQueryData(delayedKey)).toBeUndefined();
    expect(rendered).not.toContain("owner-a:owner-b");
    expect(rendered).not.toContain("owner-b:owner-a");
  } finally {
    global.fetch = originalFetch;
  }
});
