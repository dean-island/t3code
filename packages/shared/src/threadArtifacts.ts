import {
  ArtifactTarget,
  type ArtifactChange,
  type ThreadArtifact as ArtifactLink,
  type OrchestrationV2ConversationMessage,
} from "@t3tools/contracts/orchestrationV2";
import * as Schema from "effect/Schema";
const isTarget = Schema.is(ArtifactTarget);
export function changePins(pins: readonly ArtifactLink[] | undefined, change: ArtifactChange) {
  if (change.action === "import")
    return pins ?? [...new Map(change.items.map((item) => [item.url, item])).values()];
  const url = change.action === "pin" ? change.item.url : change.url;
  const rest = (pins ?? []).filter((item) => item.url !== url);
  return change.action === "pin" ? [change.item, ...rest] : rest;
}
type Message = Pick<OrchestrationV2ConversationMessage, "role" | "text" | "streaming">;

const cache = new WeakMap<Message, ArtifactLink[]>();

function links(message: Message) {
  const cached = cache.get(message);
  if (cached) return cached;
  const result: ArtifactLink[] = [];
  if (message.text.includes("https://claude.ai/") || /\.html?/iu.test(message.text)) {
    const text = message.text.replace(/```[\s\S]*?```|`[^`\n]*`/gu, "");
    for (const match of text.matchAll(
      /(?:\[([^\]\n]{1,240})\]\()?(https:\/\/claude\.ai\/(?:code\/)?artifact\/([\w-]+))(?=$|[\s?#)>.,!;])/gu,
    )) {
      result.push({ url: match[2]!, title: match[1]?.trim() || match[3]! });
    }
    for (const match of text.matchAll(/\[([^\]\n]{1,240})\]\((\/[^\n)]*?\.html?)\)/giu)) {
      const url = match[2]!;
      if (isTarget(url)) result.push({ url, title: match[1]!.trim() || url.split("/").at(-1)! });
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
      if (
        !pins.some((pin) => pin.url === item.url) &&
        (!items.has(item.url) || !item.url.endsWith("/" + item.title))
      )
        items.set(item.url, item);
    }
  }
  return [...items.values()];
}
