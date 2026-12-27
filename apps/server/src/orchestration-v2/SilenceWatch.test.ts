import { assert, it } from "@effect/vitest";
import { makeSilenceWatch } from "./RunExecutionService.ts";

it("warns once at each silence threshold and resets on activity", () => {
  const watch = makeSilenceWatch(10);
  assert.isUndefined(watch.take(30009, false));
  assert.equal(watch.take(30010, false), 30);
  assert.isUndefined(watch.take(30010, false));
  assert.equal(watch.take(60010, false), 60);
  assert.equal(watch.take(120010, false), 120);
  assert.equal(watch.dueAt(false), Infinity);
  watch.activity(130000);
  assert.equal(watch.dueAt(false), 160000);
  watch.request("approval", true);
  assert.isUndefined(watch.take(160000, false));
  watch.request("approval", false);
  assert.isUndefined(watch.take(160000, true));
  assert.equal(watch.take(160000, false), 30);
});
