import { EnvironmentId, ThreadId } from "@t3tools/contracts/baseSchemas";
import { afterEach, expect, it, vi } from "vite-plus/test";
import { threadArtifacts, savePins, readPins } from "./threadArtifacts";
const ref = { environmentId: EnvironmentId.make("env"), threadId: ThreadId.make("thread") };
const url = "https://claude.ai/artifact/Ht5NRxAgeJCupUJxfYP8cF";
const entry = { url, title: "Report" };
const message = { role: "assistant", text: `[Report](${url})`, streaming: false } as const;
afterEach(() => vi.unstubAllGlobals());
it("indexes finished assistant links once, preferring the latest title", () => {
  expect(threadArtifacts([message, { ...message, text: url + "?view=1" }, message], [])).toEqual([
    entry,
  ]);
  expect(threadArtifacts([message, { ...message, text: `[Updated](${url})` }], [])).toEqual([
    { url, title: "Updated" },
  ]);
  expect(
    threadArtifacts(
      [
        { ...message, streaming: true },
        { ...message, role: "user" },
        { ...message, text: "`" + url + "` https://claude.ai.example/artifact/invalid" },
      ],
      [],
    ),
  ).toEqual([]);
});
it("keeps pins before loaded history and isolates environments, threads and deletions", () => {
  const data = new Map<string, string>();
  vi.stubGlobal("window", {
    localStorage: {
      getItem: (k: string) => data.get(k),
      setItem: (k: string, v: string) => data.set(k, v),
      removeItem: (k: string) => data.delete(k),
    },
  });
  const other = { ...ref, threadId: ThreadId.make("other") };
  expect(savePins(ref, [entry])).toBe(true);
  expect(readPins(other)).toEqual([]);
  expect(readPins({ ...ref, environmentId: EnvironmentId.make("second") })).toEqual([]);
  const second = "https://claude.ai/code/artifact/another-id";
  expect(threadArtifacts([{ ...message, text: second }], readPins(ref))).toEqual([
    entry,
    { title: "another-id", url: second },
  ]);
  const local = { url: "/work/design.html", title: "Design" };
  savePins(other, [local]);
  expect(readPins(other)).toEqual([local]);
  savePins(other, [entry]);
  savePins(ref, []);
  expect(readPins(ref)).toEqual([]);
  expect(readPins(other)).toEqual([entry]);
  expect(threadArtifacts([message], readPins(ref))).toEqual([entry]);
});
it("ignores invalid or unsafe stored links", () => {
  vi.stubGlobal("window", {
    localStorage: {
      getItem: () => JSON.stringify([{ title: "unsafe", url: "javascript:alert(1)" }]),
    },
  });
  expect(readPins(ref)).toEqual([]);
});
it("indexes only absolute HTML links and preserves agent pin titles", () => {
  const file = "/work/design review.html";
  const links = {
    ...message,
    text:
      "[Source](/work/main.ts) [Proposal](" +
      file +
      ") [Other](//evil/page.html) [Remote](https://example.org/file.html)",
  };
  expect(threadArtifacts([links], [])).toEqual([{ url: file, title: "Proposal" }]);
  expect(threadArtifacts([links], [{ url: file, title: "Pinned" }])).toEqual([
    { url: file, title: "Pinned" },
  ]);
});
