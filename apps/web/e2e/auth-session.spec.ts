import { createHash, randomBytes, randomUUID } from "node:crypto";
import { spawnSync } from "node:child_process";
import { resolve } from "node:path";
import { expect, test, type BrowserContext, type Page, type Response } from "@playwright/test";

const api = process.env.E2E_API_URL ?? "http://127.0.0.1:18080";
const staging = new URL(api).protocol === "https:";
const email = staging ? process.env.E2E_STAGING_EMAIL : "navigation-user@e2e.invalid";
const password = staging ? process.env.E2E_STAGING_PASSWORD : "E2e-Test-Password-123!";
test.use({ trace: "off", video: "off", screenshot: "off" });

async function login(page: Page) {
  await page.goto("/login");
  let status: number;
  try {
    // Keep credentials out of Playwright action descriptions and failure artifacts.
    status = await page.evaluate(async values => {
      const csrfResponse = await fetch(values.api + "/auth/csrf", { credentials: "include" });
      const csrf = await csrfResponse.json();
      const response = await fetch(values.api + "/auth/login", {
        method: "POST", credentials: "include",
        headers: { "Content-Type": "application/json", [csrf.headerName]: csrf.token },
        body: JSON.stringify({ email: values.email, password: values.password }),
      });
      return response.status;
    }, { api, email, password });
  } catch { throw new Error("Authentication setup could not complete."); }
  expect(status).toBe(200);
  await page.goto("/dashboard");
  await expect(page.getByRole("heading", { name: "Dashboard", exact: true })).toBeVisible();
}

test("exact CORS, explicit authentication errors, and selector-only candidate routing", async ({ request, baseURL }) => {
  const allowed = await request.get(api + "/auth/csrf", { headers: { Origin: baseURL! } });
  expect(allowed.status()).toBe(200);
  expect(allowed.headers()["access-control-allow-origin"]).toBe(baseURL);
  expect(allowed.headers()["access-control-allow-credentials"]).toBe("true");
  const denied = await request.get(api + "/auth/csrf", { headers: { Origin: "https://untrusted.example" } });
  expect(denied.status()).toBe(403);
  const selectors: Record<string, string>[] = [{}, { "X-OfferTrack-Route": "candidate" }];
  for (const headers of selectors) {
    const response = await request.get(api + "/api/me", { headers });
    expect(response.status()).toBe(401);
    expect((await response.json()).code).toBe("AUTHENTICATION_REQUIRED");
  }
  const dependency = await request.get(api + "/actuator/health/dependencies", {
    headers: { "X-OfferTrack-Route": "candidate" },
  });
  // No candidate tag after promotion may return 404, but it must never grant access.
  expect([403, 404, 503]).toContain(dependency.status());
});

test("refresh-cookie-only CSRF, cross-tab refresh, and logout propagation", async ({ page, context }) => {
  test.skip(!email || !password, "Requires an authorized disposable staging account.");
  await login(page);
  const cookies = (await context.cookies(api + "/auth/refresh")).map(({ name, domain, path, secure, httpOnly, sameSite }) =>
    ({ name, domain, path, secure, httpOnly, sameSite }));
  for (const [name, path] of [["access_token", "/"], ["refresh_token", "/auth"]]) {
    expect(cookies.find(cookie => cookie.name === name)).toMatchObject({
      name, path, domain: new URL(api).hostname, secure: staging, httpOnly: true, sameSite: "Lax",
    });
  }
  const second = await context.newPage();
  await second.goto("/dashboard");
  await expect(second.getByRole("heading", { name: "Dashboard", exact: true })).toBeVisible();
  await context.clearCookies({ name: "access_token" });
  const missingCsrf = await context.request.post(api + "/auth/refresh");
  expect(missingCsrf.status()).toBe(403);
  let rotations = 0;
  context.on("request", request => { if (new URL(request.url()).pathname === "/auth/refresh") rotations++; });
  await Promise.all([page.reload(), second.reload()]);
  await expect(page.getByRole("heading", { name: "Dashboard", exact: true })).toBeVisible();
  await expect(second.getByRole("heading", { name: "Dashboard", exact: true })).toBeVisible();
  expect(rotations).toBe(1);
  await page.goto("/settings");
  await page.getByRole("button", { name: "Sign out", exact: true }).click();
  await expect(page).toHaveURL(/\/login$/);
  await expect(second).toHaveURL(/\/login$/);
  await expect(second.locator('[data-testid="protected-page-shell"]')).toHaveCount(0);
});

test("without Web Locks, removed access requires reauthentication without rotating refresh", async ({ page, context }) => {
  test.skip(!email || !password, "Requires an authorized disposable staging account.");
  await context.addInitScript(() => {
    Object.defineProperty(navigator, "locks", { configurable: true, value: undefined });
  });
  await login(page);
  let rotations = 0;
  context.on("request", request => { if (new URL(request.url()).pathname === "/auth/refresh") rotations++; });
  await context.clearCookies({ name: "access_token" });
  await page.reload();
  await expect(page).toHaveURL(/\/login$/);
  await expect(page.locator('[data-testid="protected-page-shell"]')).toHaveCount(0);
  expect(rotations).toBe(0);
});

test("logout-all invalidates another browser session and missing refresh leads to login", async ({ page, browser, baseURL }) => {
  test.skip(!email || !password, "Requires an authorized disposable staging account.");
  await login(page);
  const other = await browser.newContext({ baseURL });
  try {
    const otherPage = await other.newPage();
    await login(otherPage);
    await page.goto("/settings");
    await page.getByRole("button", { name: "Sign out all devices" }).click();
    const confirmation = page.getByRole("dialog", { name: "Sign out on all devices?" });
    await confirmation.getByRole("button", { name: "Cancel", exact: true }).click();
    await expect(page).toHaveURL(/\/settings$/);
    await otherPage.reload();
    await expect(otherPage.getByRole("heading", { name: "Dashboard", exact: true })).toBeVisible();
    await page.getByRole("button", { name: "Sign out all devices" }).click();
    await confirmation.getByRole("button", { name: "Sign out all devices", exact: true }).click();
    await expect(page).toHaveURL(/\/login$/);
    await otherPage.reload();
    await expect(otherPage).toHaveURL(/\/login$/);
    await login(otherPage);
    await other.clearCookies({ name: "access_token" });
    await other.clearCookies({ name: "refresh_token" });
    await otherPage.reload();
    await expect(otherPage).toHaveURL(/\/login$/);
  } finally { await other.close(); }
});

for (const reset of [false, true]) {
  const operation = reset ? "password reset" : "registration completion";

  test(`${operation} shows human-readable password validation`, async ({ page }) => {
    await assertPasswordFeedback(page, reset, [
      ["a123456", "Use at least 8 characters"],
      ["a1" + "😀".repeat(5), "Use at least 8 characters"],
      ["x".repeat(64) + "1", "Password is too long"],
      ["x".repeat(12) + "1" + "😀".repeat(15), "Password is too long"],
      ["12345678!", "Include at least 1 letter"],
      ["only letters", "Include at least 1 number"],
      ["OfferTrack123456", "Choose a less common password"],
    ]);
  });

  test(`${operation} sends policy-valid passwords to token validation`, async ({ page, baseURL }) => {
    test.skip(process.env.APP_ENV !== "e2e" || baseURL !== "http://127.0.0.1:13000" ||
      api !== "http://127.0.0.1:18080", "Requires the isolated local E2E services.");
    await assertPasswordFeedback(page, reset, [
      ["x1234567", "Link is invalid or expired."],
      ["Ж١" + "😀".repeat(6), "Link is invalid or expired."],
      ["x".repeat(63) + "1", "Link is invalid or expired."],
      ["x".repeat(11) + "1" + "😀".repeat(15), "Link is invalid or expired."],
      [" a phrase 8! ", "Link is invalid or expired."],
    ]);
  });
}

async function assertPasswordFeedback(page: Page, reset: boolean, cases: [string, string][]) {
  await page.goto((reset ? "/reset-password" : "/verify-email") + "#token=" + "r".repeat(43));
  if (!reset) await page.getByRole("button", { name: "Set a different password" }).click();
  await expect(page.getByText("Use a unique password with at least 8 characters, including at least 1 letter and 1 number")).toBeVisible();
  for (const [value, message] of cases) {
    const prefix = reset ? "reset-password" : "verify-email";
    await fillAuthFields(page, {
      [prefix + (reset ? "-new" : "-password")]: value,
      [prefix + "-confirm"]: value,
    });
    await page.getByRole("button", { name: reset ? "Reset password" : "Verify email and set password", exact: true }).click();
    await expect(page.locator("form").getByRole("alert")).toHaveText(message);
  }
}

async function fillAuthFields(page: Page, fields: Record<string, string>) {
  try {
    // Keep typed values out of Playwright action descriptions.
    await page.evaluate(values => {
      const setValue = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!;
      for (const [id, value] of Object.entries(values)) {
        const input = document.getElementById(id);
        if (!(input instanceof HTMLInputElement)) throw new Error("Missing auth input.");
        setValue.call(input, value);
        input.dispatchEvent(new Event("input", { bubbles: true }));
      }
    }, fields);
  } catch {
    throw new Error("Could not fill the authentication form.");
  }
}

test("verification replaces a link on the same document without carrying credentials", async ({ page, context, baseURL }) => {
  test.skip(process.env.APP_ENV !== "e2e" || baseURL !== "http://127.0.0.1:13000" ||
    api !== "http://127.0.0.1:18080", "Requires the isolated local E2E services.");
  const firstToken = "VerificationFixtureA_" + randomBytes(16).toString("base64url");
  const secondToken = "VerificationFixtureB_" + randomBytes(16).toString("base64url");
  const oldPassword = "SyntheticPw-" + randomUUID() + "-1a";
  const newPassword = "SyntheticPw-" + randomUUID() + "-1a";
  const oldName = "SyntheticName-" + randomUUID();
  const newName = "SyntheticName-" + randomUUID();
  const secrets = [firstToken, secondToken, oldPassword, newPassword, oldName, newName];
  const containsSecret = (value: string) => secrets.some(secret => value.includes(secret));
  let secretLeak = false;
  let submissions = 0;
  let submittedCurrentFields = false;
  page.on("console", entry => { secretLeak ||= containsSecret(entry.text()); });
  page.on("pageerror", error => { secretLeak ||= containsSecret(error.message); });
  page.on("request", sent => {
    secretLeak ||= containsSecret(sent.url());
    if (sent.method() !== "POST" || sent.url() !== api + "/auth/email/verify") return;
    submissions++;
    try {
      const body = sent.postDataJSON();
      submittedCurrentFields = body.token === secondToken &&
        body.newPassword === newPassword && body.name === newName;
    } catch {
      submittedCurrentFields = false;
    }
  });

  async function openFragment(fragment: string, heading = "Confirm your email") {
    await page.evaluate(hash => { window.location.hash = hash; }, fragment);
    await page.getByRole("heading", { name: heading, exact: true }).waitFor({ timeout: 5000 });
    await page.waitForFunction(() => location.hash === "", undefined, { timeout: 5000 });
    expect(await page.locator("main").getAttribute("data-same-document")).toBe("true");
    if (heading === "Confirm your email") {
      await page.getByRole("button", { name: "Set a different password" }).click();
    }
  }

  try {
    await page.goto("/verify-email");
    await expect(page.getByRole("heading", { name: "Verification link missing" })).toBeVisible();
    await page.locator("main").evaluate(main => { main.dataset.sameDocument = "true"; });

    await openFragment("token=" + firstToken);
    await fillAuthFields(page, {
      "verify-email-password": oldPassword,
      "verify-email-confirm": oldPassword,
      "verify-email-name": oldName,
    });

    await openFragment("token=" + secondToken);
    await expect.poll(() => page.locator("form input").evaluateAll(inputs =>
      inputs.length === 3 && inputs.every(input => (input as HTMLInputElement).value === ""),
    )).toBe(true);
    expect(submissions).toBe(0);
    await fillAuthFields(page, {
      "verify-email-password": newPassword,
      "verify-email-confirm": newPassword,
      "verify-email-name": newName,
    });
    await page.getByRole("button", { name: "Verify email and set password" }).click();
    await page.getByText("Link is invalid or expired.", { exact: true }).waitFor({ timeout: 5000 });
    expect(submissions).toBe(1);
    expect(submittedCurrentFields).toBe(true);

    await openFragment("token=" + firstToken + "&token=" + secondToken, "Verification link missing");
    expect(submissions).toBe(1);
    expect(secretLeak).toBe(false);
    expect(await page.evaluate(values => {
      const observed = [location.href, JSON.stringify(history.state), document.body.textContent,
        ...[localStorage, sessionStorage].map(storage => JSON.stringify(storage))];
      return observed.every(value => !values.some(secret => value?.includes(secret)));
    }, secrets)).toBe(true);

    await page.getByRole("link", { name: "Request a new verification link" }).click();
    await expect(page.getByRole("heading", { name: "Request a new verification link" })).toBeVisible();
    await expect(page.locator("form input")).toHaveCount(1);
    await page.setViewportSize({ width: 320, height: 640 });
    const address = "unknown-long-address-" + randomUUID() + "@e2e.invalid";
    await fillAuthFields(page, { "register-email": address });
    await page.locator("#register-email").press("Enter");
    await expect(page.getByRole("status")).toHaveText("New link requested.");
    await expect(page.getByRole("button", { name: /^Resend in / })).toBeDisabled();
    await expect(page.locator("main strong")).toHaveText(address);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  } finally {
    await context.close();
  }
});

test("local login resend waits for Retry-After and restores the action after success", async ({ page, baseURL }) => {
  test.skip(process.env.APP_ENV !== "e2e" || baseURL !== "http://127.0.0.1:13000" ||
    api !== "http://127.0.0.1:18080", "Requires the isolated local E2E services.");
  const headers = { "Access-Control-Allow-Origin": baseURL!, "Access-Control-Allow-Credentials": "true" };
  await page.route(api + "/auth/login", route => route.fulfill({
    status: 403, headers, json: { code: "EMAIL_NOT_VERIFIED" },
  }));
  let requests = 0;
  await page.route(api + "/auth/email/verification/resend", route => {
    requests++;
    return route.fulfill(requests === 1 ? {
      status: 429, headers: { ...headers, "Access-Control-Expose-Headers": "Retry-After", "Retry-After": "75" },
      json: { code: "RATE_LIMITED" },
    } : { status: 200, headers, json: { ok: true } });
  });
  await page.clock.install();
  await page.goto("/login");
  await expect(page.getByLabel("Email", { exact: true })).toBeVisible();
  await fillAuthFields(page, { "login-email": "unverified@e2e.invalid", "login-password": "Synthetic-" + randomUUID() });
  await page.getByRole("button", { name: "Sign in" }).click();
  const resend = page.getByRole("button", { name: "Resend verification email" });
  await resend.click();
  await expect(page.locator("form").getByRole("alert")).toContainText("Too many requests");
  await expect(page.getByRole("button", { name: /^Resend in 01:1/ })).toBeDisabled();
  await page.clock.fastForward(75_000);
  await resend.press("Enter");
  await expect(page.getByRole("status")).toHaveText("New link requested.");
  await expect(page.getByRole("button", { name: /^Resend in / })).toBeDisabled();
  await page.clock.fastForward(120_000);
  await expect(resend).toBeEnabled();
  expect(requests).toBe(2);
});

test("local Mailpit registration and reset require committed links and explicit submission", async ({ page, context, request, baseURL, browser }) => {
  test.skip(process.env.APP_ENV !== "e2e" || baseURL !== "http://127.0.0.1:13000" ||
    api !== "http://127.0.0.1:18080", "Requires the isolated local E2E services.");
  test.setTimeout(120_000);
  const address = "registration-" + randomUUID() + "@e2e.invalid";
  const initialPassword = "E2e-" + randomUUID() + "-1a";
  const mailpit = "http://127.0.0.1:58025/api/v1";
  let submissions = 0;
  page.on("request", sent => {
    if (sent.method() === "POST" && [api + "/auth/email/verify", api + "/auth/email/confirm"].includes(sent.url())) submissions++;
  });

  try {
    await page.goto("/register");
    await expect(page.getByLabel("Email", { exact: true })).toBeVisible();
    await expect(page.getByRole("link", { name: "Continue with Google" })).toHaveAttribute("href", api + "/auth/oauth2/google/start");
    await expect(page.locator("form input")).toHaveCount(2);
    await expect(page.getByRole("button", { name: "Resend verification link" })).toHaveCount(0);
    await fillAuthFields(page, { "register-email": address, "register-password": initialPassword });
    await page.getByRole("button", { name: "Sign up", exact: true }).click();
    await expect(page.getByRole("heading", { name: "Check your email" })).toBeVisible();
    await expect(page.getByText(
      `Check your inbox at ${address} for a verification link. If you haven’t received it within 5 minutes, check your spam folder.`,
      { exact: true },
    )).toBeVisible();
    await expect(page.getByRole("button", { name: "Resend verification link" })).toBeEnabled();

    const seenMessages = new Set<string>();
    async function receiveMail(subject: string, purpose?: "email_verification" | "password_reset"): Promise<string> {
      let result: string | undefined;
      try {
        await expect.poll(async () => {
          const inbox = await request.get(mailpit + "/messages", { timeout: 2000 });
          if (!inbox.ok()) return false;
          const { messages } = await inbox.json() as { messages: { ID: string; Subject: string; To: { Address: string }[] }[] };
          const received = messages.find(message => !seenMessages.has(message.ID) && message.Subject === subject &&
            message.To.some(recipient => recipient.Address === address));
          if (!received) return false;
          const message = await request.get(mailpit + "/message/" + encodeURIComponent(received.ID), { timeout: 2000 });
          if (!message.ok()) return false;
          const { Text } = await message.json() as { Text: string };
          if (!purpose) {
            if (Text.includes("token=") || Text.includes(initialPassword) || /https?:\/\//.test(Text)) return false;
            result = Text;
            seenMessages.add(received.ID);
            return true;
          }
          const match = Text.match(/^http:\/\/127\.0\.0\.1:13000\/(verify-email|reset-password)#token=([\w-]{43})\r?$/m);
          const path = purpose === "email_verification" ? "verify-email" : "reset-password";
          if (!match || match[1] !== path) return false;
          const hash = createHash("sha256").update(match[2]).digest("hex");
          const committed = spawnSync("docker", [
            "compose", "--project-name", "offertrack-e2e", "--file", resolve("../../docker-compose.e2e.yml"),
            "exec", "-T", "postgres", "psql", "-U", "offertrack_e2e", "-d", "offertrack_e2e", "-At",
          ], {
            input: "select exists(select 1 from user_auth_tokens where token_hash = '" + hash +
              "' and purpose = '" + purpose + "' and consumed_at is null);",
            encoding: "utf8", timeout: 3000,
          });
          if (committed.status !== 0 || committed.stdout?.trim() !== "t") return false;
          result = baseURL + "/" + path + "#token=" + match[2];
          seenMessages.add(received.ID);
          return true;
        }, { timeout: 20_000, message: "Expected mail and durable completion" }).toBe(true);
        if (!result) throw new Error();
        return result;
      } catch {
        throw new Error("Could not retrieve committed local mail.");
      }
    }

    const link = await receiveMail("Verify your OfferTrack email", "email_verification");
    await page.getByRole("button", { name: "Resend verification link" }).click();
    await expect(page.getByRole("status")).toHaveText("New link requested.");
    await expect(page.getByRole("button", { name: /^Resend in / })).toBeDisabled();
    const resent = await receiveMail("Verify your OfferTrack email", "email_verification");
    expect(resent !== link).toBe(true);

    async function openVerificationLink() {
      try {
        // Avoid putting the fragment in a navigation step title.
        await page.evaluate(url => { window.location.assign(url); }, resent);
        await page.getByRole("heading", { name: "Confirm your email" }).waitFor({ timeout: 5000 });
      } catch {
        throw new Error("Could not open the verification form.");
      }
      expect(await page.evaluate(() => window.location.hash === "")).toBe(true);
    }

    await openVerificationLink();
    await page.reload();
    await expect(page.getByRole("heading", { name: "Verification link missing" })).toBeVisible();
    expect(submissions).toBe(0);
    await page.locator("main").evaluate(main => { main.dataset.sameDocument = "true"; });
    await openVerificationLink();
    expect(await page.locator("main").getAttribute("data-same-document")).toBe("true");
    expect(submissions).toBe(0);
    const otherBrowser = await browser.newContext({ baseURL });
    try {
      const otherTab = await otherBrowser.newPage();
      await otherTab.goto("/verify-email");
      await expect(otherTab.getByRole("heading", { name: "Verification link missing" })).toBeVisible();
      await otherTab.evaluate(url => { window.location.assign(url); }, resent);
      await expect(otherTab.getByRole("heading", { name: "Confirm your email" })).toBeVisible();
      await otherTab.getByRole("button", { name: "Confirm email" }).click({ timeout: 5000 });
      await expect(otherTab.getByRole("heading", { name: "Set your password" })).toBeVisible();
      await fillAuthFields(otherTab, {
        "verify-email-password": "OfferTrack123456",
        "verify-email-confirm": "OfferTrack123456",
      });
      await otherTab.getByRole("button", { name: "Verify email and set password" }).click();
      await expect(otherTab.locator("form").getByRole("alert")).toHaveText("Choose a less common password");
    } finally {
      await otherBrowser.close();
    }
    await expect(page.getByLabel(/password/i)).toHaveCount(0);
    await page.getByRole("button", { name: "Confirm email" }).click();
    await expect(page.getByRole("heading", { name: "Email verified" })).toBeVisible();
    expect(submissions).toBe(1);
    expect((await context.cookies(api)).some(cookie => cookie.name === "registration")).toBe(false);
    const cookieNames = (await context.cookies(api + "/auth/refresh")).map(cookie => cookie.name);
    expect(cookieNames).not.toContain("access_token");
    expect(cookieNames).not.toContain("refresh_token");

    await page.getByRole("link", { name: "Sign in" }).click();
    await expect(page.getByRole("heading", { name: "Sign in" })).toBeVisible();
    await fillAuthFields(page, { "login-email": address, "login-password": initialPassword });
    await page.getByRole("button", { name: "Sign in", exact: true }).click();
    await expect(page.getByRole("heading", { name: "Dashboard", exact: true })).toBeVisible();
    const another = await browser.newContext({ baseURL });
    const control = await browser.newContext({ baseURL });
    try {
      const anotherPage = await another.newPage();
      await anotherPage.goto("/login");
      await expect(anotherPage.getByRole("heading", { name: "Sign in" })).toBeVisible();
      await fillAuthFields(anotherPage, { "login-email": address, "login-password": initialPassword });
      await anotherPage.getByRole("button", { name: "Sign in", exact: true }).click();
      await expect(anotherPage.getByRole("heading", { name: "Dashboard", exact: true })).toBeVisible();
      const controlPage = await control.newPage();
      await login(controlPage);

      // A's form remains mounted while its session cookies are replaced with B's.
      // No login request or auth event runs in this page during the switch.
      await page.goto("/settings");
      const target = page.getByLabel("Target role");
      await expect(target).toBeVisible();
      const accountId = async (session: BrowserContext): Promise<string> => {
        const response = await session.request.get(api + "/api/me");
        expect(response.status()).toBe(200);
        return (await response.json()).id;
      };
      const aId = await accountId(another);
      const bId = await accountId(control);
      const readSettings = async (session: BrowserContext) => {
        const response = await session.request.get(api + "/api/settings", {
          headers: { "X-Expected-User-Id": session === another ? aId : bId },
        });
        expect(response.status()).toBe(200);
        return response.json();
      };
      const aSettings = await readSettings(another);
      const bSettings = await readSettings(control);
      await target.fill("Synthetic stale account edit");
      const originalCookies = await context.cookies();
      try {
        await context.clearCookies();
        await context.addCookies(await control.cookies());
        const freshCsrf = page.waitForResponse(response => response.url() === api + "/auth/csrf");
        const rejectedWrite = page.waitForResponse(response => response.url() === api + "/api/settings" &&
          response.request().method() === "PUT");
        await page.getByRole("button", { name: "Save changes" }).click();
        expect((await freshCsrf).status()).toBe(200);
        const rejected = await rejectedWrite;
        expect(rejected.status()).toBe(403);
        expect((await rejected.json()).code).toBe("AUTH_IDENTITY_MISMATCH");
        expect(await readSettings(another)).toEqual(aSettings);
        expect(await readSettings(control)).toEqual(bSettings);
      } finally {
        await context.clearCookies();
        await context.addCookies(originalCookies);
      }
      await page.reload();
      await expect(target).toBeVisible();
      await target.fill("Synthetic same account edit");
      await page.getByRole("button", { name: "Save changes" }).click();
      await expect(page.getByRole("status")).toHaveText("Settings saved.");
      expect((await readSettings(another)).targetRole)
        .toBe("Synthetic same account edit");
      expect(await readSettings(control)).toEqual(bSettings);

      // A new filtered read from the mounted Applications page still belongs
      // to A after a silent cookie switch. B may load only after revalidation.
      const initialRead = page.waitForResponse(response => response.url() === api + "/api/applications" &&
        response.status() === 200);
      await page.goto("/applications");
      expect((await (await initialRead).request().allHeaders())["x-expected-user-id"] === aId).toBe(true);
      const search = page.getByRole("textbox", { name: "Search applications" });
      await expect(search).toBeVisible();
      await search.fill("Synthetic account switch probe");
      const isSearchRead = (response: Response) => {
        const url = new URL(response.url());
        return url.pathname === "/api/applications" &&
          url.searchParams.get("search") === "Synthetic account switch probe";
      };
      const savedCookies = await context.cookies();
      try {
        await context.clearCookies();
        await context.addCookies(await control.cookies());
        const rejectedRead = page.waitForResponse(response => isSearchRead(response) && response.status() === 403);
        const revalidated = page.waitForResponse(response => response.url() === api + "/api/me" &&
          response.status() === 200);
        const acceptedRead = page.waitForResponse(response => isSearchRead(response) && response.status() === 200);
        await page.getByRole("button", { name: "Search applications", exact: true }).click();
        const rejected = await rejectedRead;
        expect((await rejected.request().allHeaders())["x-expected-user-id"] === aId).toBe(true);
        expect((await rejected.json()).code).toBe("AUTH_IDENTITY_MISMATCH");
        expect((await (await revalidated).json()).id === bId).toBe(true);
        expect((await (await acceptedRead).request().allHeaders())["x-expected-user-id"] === bId).toBe(true);
        await page.getByRole("link", { name: "Settings", exact: true }).click();
        await expect(page.getByLabel("Target role")).toHaveValue(bSettings.targetRole ?? "");
      } finally {
        await context.clearCookies();
        await context.addCookies(savedCookies);
      }
      const signedInTab = await context.newPage();
      await signedInTab.goto("/dashboard");
      await expect(signedInTab.getByRole("heading", { name: "Dashboard", exact: true })).toBeVisible();
      await page.goto("/forgot-password");
      await expect(page.getByRole("heading", { name: "Reset password" })).toBeVisible();
      await fillAuthFields(page, { "forgot-password-email": address });
      await page.getByRole("button", { name: "Send reset link" }).click();
      await expect(page.getByRole("heading", { name: "Check your email" })).toBeVisible();
      const resetLink = await receiveMail("Reset your OfferTrack password", "password_reset");
      let resetSubmissions = 0;
      page.on("request", sent => {
        if (sent.method() === "POST" && sent.url() === api + "/auth/password/reset") resetSubmissions++;
      });
      await page.evaluate(url => { window.location.assign(url); }, resetLink);
      await expect(page.getByRole("heading", { name: "Choose a new password" })).toBeVisible();
      expect(await page.evaluate(() => location.hash === "")).toBe(true);
      expect(resetSubmissions).toBe(0);
      const newPassword = "E2e-" + randomUUID() + "-2b";
      await fillAuthFields(page, { "reset-password-new": newPassword, "reset-password-confirm": newPassword });
      await page.getByRole("button", { name: "Reset password", exact: true }).click();
      await expect(page.getByRole("heading", { name: "Password reset" })).toBeVisible();
      expect(resetSubmissions).toBe(1);
      await signedInTab.reload();
      await expect(signedInTab).toHaveURL(/\/login$/);
      await expect(page.getByRole("heading", { name: "Password reset" })).toBeVisible();
      await expect(page.getByRole("link", { name: "Sign in" })).toHaveAttribute("href", "/login");
      await signedInTab.close();
      const notice = await receiveMail("Your OfferTrack password changed");
      expect(notice.includes(newPassword)).toBe(false);
      for (const session of [context, another]) {
        expect((await session.request.get(api + "/api/me")).status()).toBe(401);
      }
      expect((await control.request.get(api + "/api/me")).status()).toBe(200);
      await anotherPage.reload();
      await expect(anotherPage).toHaveURL(/\/login$/);
      await controlPage.reload();
      await expect(controlPage.getByRole("heading", { name: "Dashboard", exact: true })).toBeVisible();
      await page.evaluate(url => { window.location.assign(url); }, resetLink);
      await expect(page.getByRole("heading", { name: "Choose a new password" })).toBeVisible();
      await fillAuthFields(page, { "reset-password-new": newPassword, "reset-password-confirm": newPassword });
      await page.getByRole("button", { name: "Reset password", exact: true }).click();
      await expect(page.locator("form").getByRole("alert")).toBeVisible();
      await page.goto("/login");
      await expect(page.getByRole("heading", { name: "Sign in" })).toBeVisible();
      await fillAuthFields(page, { "login-email": address, "login-password": initialPassword });
      const rejectedLogin = page.waitForResponse(response => response.url() === api + "/auth/login" && response.request().method() === "POST");
      await page.getByRole("button", { name: "Sign in", exact: true }).click();
      expect((await rejectedLogin).status()).toBe(401);
      await expect(page.locator("form").getByText("Please sign in again.", { exact: true })).toBeVisible();
      await fillAuthFields(page, { "login-email": address, "login-password": newPassword });
      await page.getByRole("button", { name: "Sign in", exact: true }).click();
      await expect(page.getByRole("heading", { name: "Dashboard", exact: true })).toBeVisible();
    } finally {
      await another.close();
      await control.close();
    }

  } finally {
    // Close before teardown can include auth form values in a failure snapshot.
    await context.close();
  }
});

test("forged forwarding chains cannot evade the browser IP login limit", async ({ request, baseURL }) => {
  test.skip(process.env.E2E_RATE_LIMIT_PROBE !== "true", "Opt-in probe consumes the source IP login window.");
  const csrfResponse = await request.get(api + "/auth/csrf", { headers: { Origin: baseURL! } });
  const csrf = await csrfResponse.json();
  let limited = false;
  for (let index = 0; index < 21; index++) {
    const response = await request.post(api + "/auth/login", {
      headers: {
        Origin: baseURL!, [csrf.headerName]: csrf.token,
        "X-Forwarded-For": "192.0.2." + (index + 1),
        Forwarded: "for=198.51.100." + (index + 1),
        "X-Forwarded-Host": "untrusted.example", "X-Forwarded-Proto": "http",
        "X-Forwarded-Port": "81", "X-Forwarded-Prefix": "/forged",
      },
      data: { email: "forwarding-probe-" + crypto.randomUUID() + "@example.invalid", password: "Invalid1!" },
    });
    if (response.status() === 429) { limited = true; break; }
    expect(response.status()).toBe(401);
  }
  expect(limited).toBe(true);
});
