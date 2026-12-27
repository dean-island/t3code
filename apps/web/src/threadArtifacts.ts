import { scopedThreadKey } from "@t3tools/client-runtime/environment";
import * as Schema from "effect/Schema";
import { ThreadArtifact } from "@t3tools/contracts/orchestrationV2";
import type { ScopedThreadRef } from "@t3tools/contracts/environment";

export type ArtifactLink = { title: string; url: string };
export { threadArtifacts } from "@t3tools/shared/threadArtifacts";
const validPin = Schema.is(ThreadArtifact);
const key = (ref: ScopedThreadRef) => "t3code:artifact-pins:v1:" + scopedThreadKey(ref);

export function readPins(ref: ScopedThreadRef): ArtifactLink[] {
  try {
    const pins: unknown = JSON.parse(window.localStorage.getItem(key(ref)) ?? "[]");
    if (Array.isArray(pins)) return pins.filter(validPin);
  } catch {
    /* Storage may be unavailable. */
  }
  return [];
}
export function savePins(ref: ScopedThreadRef, pins: readonly ArtifactLink[]) {
  try {
    if (pins.length) window.localStorage.setItem(key(ref), JSON.stringify(pins));
    else window.localStorage.removeItem(key(ref));
    return true;
  } catch {
    return false;
  }
}
