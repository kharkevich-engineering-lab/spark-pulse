/** The cables between the nodes, and what each is carrying. */

import { useI18n } from "@/lib/i18n";
import { cn } from "@/lib/utils";
import { carried, formatGbps, liveTraffic, type FabricLink, type FabricLinkEnd } from "@/lib/fabricLinks";
import type { NodeUsage } from "@/lib/types";

interface FabricLinksProps {
  links: FabricLink[];
  usage: Map<string, NodeUsage>;
  now: number;
}

function End({ name, detail, right = false }: { name: string; detail?: string; right?: boolean }) {
  return (
    <div className={cn("min-w-0 rounded-md border border-line bg-bg2 px-3 py-2", right && "text-right")}>
      <p className="truncate text-[13px] font-semibold">{name}</p>
      {detail && (
        <p className="truncate font-mono text-[11.5px] text-muted" title={detail}>
          {detail}
        </p>
      )}
    </div>
  );
}

export function FabricLinks({ links, usage, now }: FabricLinksProps) {
  const { t, language } = useI18n();
  if (links.length === 0) return null;
  const rate = (end: FabricLinkEnd, way: "tx" | "rx") =>
    carried(liveTraffic(usage.get(end.id), now), end.netdevs, way);
  return (
    <ul className="space-y-3 border-b border-line px-4 py-3" data-testid="fabric-links">
      {links.map((link) => {
        const other = link.b?.name ?? t("fabric.switch");
        // Either end can say what crossed the cable; the sender first.
        const there = rate(link.a, "tx") ?? (link.b && rate(link.b, "rx"));
        const back = (link.b && rate(link.b, "tx")) ?? rate(link.a, "rx");
        const state = !link.up ? t("fabric.linkDown") : link.configured ? t("fabric.linkUp") : t("fabric.statusProposed");
        const gbps = (value: number | null) => t("fabric.gbps", { rate: formatGbps(value, language) });
        return (
          <li
            key={link.key}
            data-testid={`fabric-link-${link.key}`}
            className="grid grid-cols-[minmax(0,1fr)_minmax(96px,1.2fr)_minmax(0,1fr)] items-center gap-2"
          >
            <End name={link.a.name} detail={link.a.netdevs.join(", ")} />
            <div className="text-center font-mono text-[12px] tabular-nums">
              <p aria-label={t("fabric.fromTo", { from: link.a.name, to: other, rate: gbps(there) })}>{gbps(there)} →</p>
              <div
                className={cn(
                  "my-1 border-t-2",
                  !link.up ? "border-dashed border-bad" : link.configured ? "border-good" : "border-dashed border-warn",
                )}
              />
              <p aria-label={t("fabric.fromTo", { from: other, to: link.a.name, rate: gbps(back) })}>← {gbps(back)}</p>
              <p className="font-sans text-[11.5px] text-muted">{state}</p>
            </div>
            <End right name={other} detail={link.b?.netdevs.join(", ")} />
          </li>
        );
      })}
    </ul>
  );
}

export default FabricLinks;
