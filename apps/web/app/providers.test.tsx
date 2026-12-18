/** @jest-environment jsdom */
import { act, render, screen } from "@testing-library/react";
import { useQueryClient, type QueryClient } from "@tanstack/react-query";
import { emitAuthEvent } from "@/lib/auth-coordinator";
import { queryKeys } from "@/lib/query-keys";
import { Providers } from "./providers";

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
