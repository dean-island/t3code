import { AuthOrchestrationOperateScope, AuthPreviewOperateScope } from "@t3tools/contracts/auth";
import { threadEnvironment } from "~/state/threads";
import { useOrchestrationCommand } from "~/state/use-orchestration-command";
import { useEnvironmentScope, readPreparedConnection } from "~/state/session";
import { assetEnvironment } from "~/state/assets";
import { previewEnvironment } from "~/state/preview";
import { useAtomCommand } from "~/state/use-atom-command";
import { useAtomQueryRunner } from "~/state/use-atom-query-runner";
import { openFileInPreview } from "~/browser/openFileInPreview";
import { useId, useState, useEffect, useRef } from "react";
import { useGT } from "gt-react";
import { ExternalLinkIcon, PinIcon, PinOffIcon, PanelsTopLeftIcon } from "lucide-react";
import type { ScopedThreadRef } from "@t3tools/contracts/environment";
import { useQuietThreadProjection } from "~/state/entities";
import { useOpenLink } from "~/browser/useOpenLink";
import { readPins, savePins, threadArtifacts } from "~/threadArtifacts";
import { ThreadDetailsControl } from "./ThreadDetailsControl";
import { ThreadDetailsSection } from "./ThreadDetailsSection";

export function ThreadArtifacts({
  threadRef,
  workspaceRoot,
}: {
  threadRef: ScopedThreadRef;
  workspaceRoot: string | undefined;
}) {
  const projection = useQuietThreadProjection(threadRef);
  const [legacy] = useState(() => readPins(threadRef));
  const saved = projection?.projection.thread.artifactPins;
  const pins = saved ?? legacy;
  const update = useOrchestrationCommand(threadEnvironment.updateMetadata, {
    reportFailure: false,
  });
  const canEdit = useEnvironmentScope(threadRef.environmentId, AuthOrchestrationOperateScope);
  const canPreview = useEnvironmentScope(threadRef.environmentId, AuthPreviewOperateScope);
  const createAssetUrl = useAtomQueryRunner(assetEnvironment.createUrl, {
    reportFailure: false,
    refresh: true,
  });
  const openPreview = useAtomCommand(previewEnvironment.open, { reportFailure: false });
  const imported = useRef(false);
  const [error, setError] = useState<string | null>(null);
  const items = threadArtifacts(projection?.projection.messages ?? [], pins);
  const open = useOpenLink(threadRef);
  const gt = useGT();
  const id = useId();
  // oxlint-disable-next-line t3code/no-unreasoned-state-sync -- Mirror pins locally because the official app drops unknown fields on rewrite.
  useEffect(() => {
    if (saved !== undefined) savePins(threadRef, saved);
  }, [saved, threadRef]);
  // oxlint-disable-next-line t3code/no-unreasoned-state-sync -- Import legacy localStorage pins once when this thread connects.
  useEffect(() => {
    if (!projection || !legacy.length || !canEdit || imported.current || saved !== undefined)
      return;
    imported.current = true;
    void update({
      environmentId: threadRef.environmentId,
      input: { threadId: threadRef.threadId, artifactChange: { action: "import", items: legacy } },
    }).then((result) => {
      if (result._tag === "Failure") setError(gt`Could not save artifact pins`);
    });
  }, [projection, legacy, canEdit, update, threadRef, saved, gt]);
  if (!items.length) return null;
  return (
    <ThreadDetailsSection title={gt`Artifacts`} headingId={id} data-thread-details-block="">
      {items.map((item) => {
        const pinned = pins.some((pin) => pin.url === item.url);
        const Pin = pinned ? PinOffIcon : PinIcon;
        const pinLabel = pinned ? gt`Unpin artifact` : gt`Pin artifact`;
        const external = gt`Open in system browser`;
        const local = item.url.startsWith("/");
        const visit = (preference: "app" | "system") => {
          setError(null);
          if (local) {
            const connection = readPreparedConnection(threadRef.environmentId);
            if (!connection || !canPreview) {
              setError(gt`Could not open artifact`);
              return;
            }
            void openFileInPreview({
              threadRef,
              filePath: item.url,
              workspaceRoot,
              httpBaseUrl: connection.httpBaseUrl,
              createAssetUrl,
              openPreview,
            })
              .then((result) => {
                if (result._tag === "Failure") setError(gt`Could not open artifact`);
              })
              .catch(() => setError(gt`Could not open artifact`));
            return;
          }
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
            {!local && (
              <ThreadDetailsControl
                part="icon"
                title={external}
                aria-label={external}
                onClick={() => visit("system")}
              >
                <ExternalLinkIcon className="size-3.5" />
              </ThreadDetailsControl>
            )}
            <ThreadDetailsControl
              disabled={!canEdit}
              part="icon"
              title={pinLabel}
              aria-label={pinLabel}
              onClick={() => {
                setError(null);
                void update({
                  environmentId: threadRef.environmentId,
                  input: {
                    threadId: threadRef.threadId,
                    artifactChange: pinned
                      ? { action: "unpin", url: item.url }
                      : { action: "pin", item },
                  },
                }).then((result) => {
                  if (result._tag === "Failure") setError(gt`Could not save artifact pins`);
                });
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
