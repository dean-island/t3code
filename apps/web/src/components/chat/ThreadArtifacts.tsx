import { useId, useState } from "react";
import { useGT } from "gt-react";
import { ExternalLinkIcon, PinIcon, PinOffIcon, PanelsTopLeftIcon } from "lucide-react";
import type { ScopedThreadRef } from "@t3tools/contracts";
import { useQuietThreadProjection } from "~/state/entities";
import { useOpenLink } from "~/browser/useOpenLink";
import { readPins, savePins, threadArtifacts } from "~/threadArtifacts";
import { ThreadDetailsControl } from "./ThreadDetailsControl";
import { ThreadDetailsSection } from "./ThreadDetailsSection";

export function ThreadArtifacts({ threadRef }: { threadRef: ScopedThreadRef }) {
  const projection = useQuietThreadProjection(threadRef);
  const [pins, setPins] = useState(() => readPins(threadRef));
  const [error, setError] = useState<string | null>(null);
  const items = threadArtifacts(projection?.projection.messages ?? [], pins);
  const open = useOpenLink(threadRef);
  const gt = useGT();
  const id = useId();
  if (!items.length) return null;
  return (
    <ThreadDetailsSection title={gt`Artifacts`} headingId={id} data-thread-details-block="">
      {items.map((item) => {
        const pinned = pins.some((pin) => pin.url === item.url);
        const Pin = pinned ? PinOffIcon : PinIcon;
        const pinLabel = pinned ? gt`Unpin artifact` : gt`Pin artifact`;
        const external = gt`Open in system browser`;
        const visit = (preference: "app" | "system") => {
          setError(null);
          void open(item.url, { preference }).catch(() => setError(gt`Could not open artifact`));
        };
        return (
          <div key={item.url} className="flex min-w-0 items-center gap-1">
            <ThreadDetailsControl
              className="min-w-0 flex-1"
              title={item.title}
              onClick={() => visit("app")}
            >
              {pinned ? (
                <PinIcon className="size-3.5 fill-current" />
              ) : (
                <PanelsTopLeftIcon className="size-3.5" />
              )}
              <span className="truncate">{item.title}</span>
            </ThreadDetailsControl>
            <ThreadDetailsControl
              part="icon"
              title={external}
              aria-label={external}
              onClick={() => visit("system")}
            >
              <ExternalLinkIcon className="size-3.5" />
            </ThreadDetailsControl>
            <ThreadDetailsControl
              part="icon"
              title={pinLabel}
              aria-label={pinLabel}
              onClick={() => {
                const next = pinned ? pins.filter((pin) => pin.url !== item.url) : [item, ...pins];
                if (savePins(threadRef, next)) {
                  setPins(next);
                  setError(null);
                } else setError(gt`Could not save artifact pins`);
              }}
            >
              <Pin className="size-3.5" />
            </ThreadDetailsControl>
          </div>
        );
      })}
      {error ? (
        <p role="alert" className="text-xs text-destructive-foreground">
          {error}
        </p>
      ) : null}
    </ThreadDetailsSection>
  );
}
