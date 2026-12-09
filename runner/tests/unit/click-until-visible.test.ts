// fixtures/dom.ts clickUntilVisible: the retry loop FE-REG-002/003/004 use to get past a control that is in the
// server-rendered HTML before React has attached its handler. No browser: the locators are stubs that implement only
// the two calls the helper makes, so this checks the loop itself (how often it clicks, when it prepares, what it says
// when it gives up) and nothing about the signup form.
import { describe, test, expect } from "vitest";
import type { Locator } from "playwright";
import { clickUntilVisible } from "../../fixtures/dom.js";

function stubs(visibleAfterClicks: number) {
  const state = { clicks: 0, prepares: 0 };
  const trigger = {
    click: async () => {
      state.clicks++;
    },
    toString: () => "trigger-stub"
  } as unknown as Locator;
  const expected = {
    waitFor: async () => {
      if (state.clicks < visibleAfterClicks) {
        throw new Error("locator.waitFor: Timeout 2000ms exceeded.\nCall log:\n  - waiting for expected-stub to be visible");
      }
    },
    toString: () => "expected-stub"
  } as unknown as Locator;
  return { state, trigger, expected };
}

describe("clickUntilVisible (fixtures/dom.ts)", () => {
  test("a click that works the first time is a single click", async () => {
    const { state, trigger, expected } = stubs(1);
    await clickUntilVisible(trigger, expected, { interval: 5, timeout: 2_000 });
    expect(state.clicks).toBe(1);
  });

  test("clicks again until the expected element shows, running prepare before every click", async () => {
    const { state, trigger, expected } = stubs(3);
    await clickUntilVisible(trigger, expected, {
      interval: 5,
      timeout: 5_000,
      prepare: async () => {
        state.prepares++;
      }
    });
    expect(state.clicks).toBe(3);
    expect(state.prepares).toBe(3);
  });

  test("gives up after the timeout, naming both locators and the last failure", async () => {
    const { state, trigger, expected } = stubs(Number.POSITIVE_INFINITY);
    await expect(clickUntilVisible(trigger, expected, { interval: 5, timeout: 150 })).rejects.toThrow(
      /clicking trigger-stub for 150 ms never made expected-stub visible \(last attempt: locator\.waitFor: Timeout 2000ms exceeded\.\)/
    );
    expect(state.clicks).toBeGreaterThan(1);
  });
});
