// DOM-helper shims that read like Playwright's `expect(loc).toBeVisible()`
// while staying compatible with Vitest as the test runner. Vitest's expect
// doesn't ship Playwright's locator matchers, so we wrap waitFor() calls.
import type { Locator } from "playwright";
import { vi } from "vitest";

export async function expectVisible(loc: Locator, opts: { timeout?: number } = {}): Promise<void> {
  await loc.waitFor({ state: "visible", timeout: opts.timeout ?? 10_000 });
}

export async function expectHidden(loc: Locator, opts: { timeout?: number } = {}): Promise<void> {
  await loc.waitFor({ state: "hidden", timeout: opts.timeout ?? 10_000 });
}

/**
 * Clicks `trigger` until `expected` is visible, clicking again every `interval` ms for up to `timeout` ms. For a control
 * that is in the server-rendered HTML before React has hydrated it: such a click lands on an element with no handler yet
 * and is lost without an error, so a single click can "pass" and show nothing (staging's SSR signup form ships an enabled
 * `<button type="button">` ahead of its handler; the early click is why FE-REG-002/003/004 failed 10 times in 27 scheduled
 * runs while a passing run takes about 2 s). Each click is bounded by `attemptTimeout` and each wait for `expected` too,
 * so one stuck attempt cannot eat the whole budget.
 *
 * `prepare` runs before every click: use it to fill the fields in again. React Hook Form writes a form's default values
 * into the inputs it registers at hydration, so text typed into the server-rendered form just before that can be reset,
 * and the click that follows would then validate empty fields instead of the ones the test meant.
 *
 * Only for a click that is safe to repeat: the validation of a form (the form's `trigger()` is idempotent), a toggle that
 * settles on the same state. Never for a submit that creates something.
 */
export async function clickUntilVisible(
  trigger: Locator,
  expected: Locator,
  opts: { prepare?: () => Promise<void>; timeout?: number; interval?: number; attemptTimeout?: number } = {}
): Promise<void> {
  const timeout = opts.timeout ?? 30_000;
  const interval = opts.interval ?? 500;
  const attemptTimeout = opts.attemptTimeout ?? 2_000;
  try {
    await vi.waitFor(
      async () => {
        await opts.prepare?.();
        await trigger.click({ timeout: attemptTimeout });
        await expected.waitFor({ state: "visible", timeout: attemptTimeout });
      },
      { timeout, interval }
    );
  } catch (err) {
    const last = err instanceof Error ? err.message.split("\n")[0] : String(err);
    throw new Error(
      `clicking ${trigger.toString()} for ${timeout} ms never made ${expected.toString()} visible (last attempt: ${last})`
    );
  }
}

export async function isVisible(loc: Locator, timeout: number = 1_000): Promise<boolean> {
  try {
    await loc.waitFor({ state: "visible", timeout });
    return true;
  } catch {
    return false;
  }
}

export async function countOf(loc: Locator): Promise<number> {
  return loc.count();
}

export async function expectCount(loc: Locator, expected: number): Promise<void> {
  const actual = await loc.count();
  if (actual !== expected) {
    throw new Error(`Expected count ${expected}, got ${actual} for ${loc.toString()}`);
  }
}

export async function expectMinCount(loc: Locator, min: number): Promise<void> {
  const actual = await loc.count();
  if (actual < min) {
    throw new Error(`Expected at least ${min}, got ${actual} for ${loc.toString()}`);
  }
}
