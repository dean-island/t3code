import { scopedThreadKey } from "@t3tools/client-runtime/environment";
import type { ScopedThreadRef, OrchestrationV2ConversationMessage } from "@t3tools/contracts";

export type ArtifactLink = { title: string; url: string };
type Message = Pick<OrchestrationV2ConversationMessage, "role" | "text" | "streaming">;
const canonical = /^https:\/\/claude\.ai\/(?:code\/)?artifact\/[\w-]+$/u;
const cache = new WeakMap<Message, ArtifactLink[]>();

function links(message: Message) {
  const cached = cache.get(message);
  if (cached) return cached;
  const result: ArtifactLink[] = [];
  if (message.text.includes("https://claude.ai/")) {
    const text = message.text.replace(/```[\s\S]*?```|`[^`\n]*`/gu, "");
    for (const match of text.matchAll(
      /(?:\[([^\]\n]{1,240})\]\()?(https:\/\/claude\.ai\/(?:code\/)?artifact\/([\w-]+))(?=$|[\s?#)>.,!;])/gu,
    )) {
      result.push({ url: match[2]!, title: match[1]?.trim() || match[3]! });
    }
  }
  cache.set(message, result);
  return result;
}

export function threadArtifacts(messages: readonly Message[], pins: readonly ArtifactLink[]) {
  const items = new Map(pins.map((pin) => [pin.url, pin]));
  for (const message of messages) {
    if (message.role !== "assistant" || message.streaming) continue;
    for (const item of links(message)) {
      if (!items.has(item.url) || !item.url.endsWith("/" + item.title)) items.set(item.url, item);
    }
  }
  return [...items.values()];
}

const key = (ref: ScopedThreadRef) => "t3code:artifact-pins:v1:" + scopedThreadKey(ref);

export function readPins(ref: ScopedThreadRef): ArtifactLink[] {
  try {
    const pins: unknown = JSON.parse(window.localStorage.getItem(key(ref)) ?? "[]");
    if (Array.isArray(pins))
      return pins.filter(
        (p): p is ArtifactLink =>
          typeof p?.title === "string" && typeof p.url === "string" && canonical.test(p.url),
      );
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
