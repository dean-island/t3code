import { afterEach, expect, it, vi } from "vite-plus/test";

afterEach(() => {
  vi.unstubAllGlobals();
  vi.resetModules();
});

it.each([
  ["browser", undefined, false],
  ["official desktop", {}, false],
  ["disabled marker", { isLocalBuild: false }, false],
  ["local desktop", { isLocalBuild: true }, true],
] as const)("detects the build in %s", async (_, desktopBridge, expected) => {
  vi.stubGlobal("window", { desktopBridge });
  const { isLocalDesktopBuild } = await import("./env.ts");
  expect(isLocalDesktopBuild).toBe(expected);
});
