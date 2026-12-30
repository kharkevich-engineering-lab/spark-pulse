/** The one shape every Library page has: a catalogue, and where it comes from.
 *
 * Engines, models, recipes and mods each come from somewhere — an engine
 * index, a model hub, an OCI registry, a directory — and the place that said
 * where used to be somewhere else: Settings → Library for three of them, a
 * Collections page that listed the registries a second time, nothing at all
 * for mods. So each kind's page now has two sections, the same two on every
 * page: **Catalogue** (what the sources offer and what the nodes hold, with
 * one action per row) and **Sources** (where this kind comes from). The
 * section is the URL hash — `/recipes#sources` is a link somebody can send —
 * and the header's one primary action follows it: *Get* on the catalogue,
 * *Add source* on the sources. A kind that has more to show than that adds a
 * section of its own between the two: Models has its engine caches.
 */

import type { ReactNode } from "react";
import { useLocation, useNavigate } from "react-router-dom";
import type { LucideIcon } from "lucide-react";
import { useI18n } from "@/lib/i18n";
import { Button, PageHeader, Tabs, tabTips } from "@/ui";

/** A section only this kind has. Its `id` is the URL hash. */
export interface LibraryExtraSection {
  id: string;
  label: string;
  content: ReactNode;
}

export interface LibraryAction {
  label: string;
  icon?: LucideIcon;
  onClick: () => void;
}

export interface LibraryKindPageProps {
  title: string;
  /** One line under the title: what is on disk, how many are held. */
  description?: ReactNode;
  /** The primary action on the catalogue: get one. */
  action?: LibraryAction;
  /** The primary action on the sources: add one. */
  sourcesAction?: LibraryAction;
  /** How many sources there are, shown as the tab's count. */
  sourcesCount?: number;
  catalogue: ReactNode;
  sources: ReactNode;
  extra?: LibraryExtraSection;
}

export function sectionForHash(hash: string, extraId?: string): string {
  const id = hash.replace(/^#/, "");
  return id === "sources" || (id !== "" && id === extraId) ? id : "catalogue";
}

export default function LibraryKindPage({
  title,
  description,
  action,
  sourcesAction,
  sourcesCount,
  catalogue,
  sources,
  extra,
}: LibraryKindPageProps) {
  const { t } = useI18n();
  const location = useLocation();
  const navigate = useNavigate();
  const section = sectionForHash(location.hash, extra?.id);
  const primary = section === "sources" ? sourcesAction : section === "catalogue" ? action : undefined;

  const select = (id: string) => {
    void navigate({ pathname: location.pathname, hash: id === "catalogue" ? "" : id }, { replace: true });
  };

  return (
    <div>
      <PageHeader
        eyebrow={t("nav.library")}
        title={title}
        description={description}
        actions={
          primary ? (
            <Button tip={t("tips.libraryKindPage.primaryAction")} variant="primary" icon={primary.icon} onClick={primary.onClick}>
              {primary.label}
            </Button>
          ) : undefined
        }
      />
      <Tabs
        variant="sections"
        label={t("library.sectionsLabel")}
        value={section}
        onChange={select}
        className="mb-4"
        tabs={tabTips([
          { id: "catalogue", label: t("library.catalogue") },
          ...(extra ? [{ id: extra.id, label: extra.label }] : []),
          { id: "sources", label: t("library.sources"), count: sourcesCount },
        ], { catalogue: t("tips.libraryKindPage.sectionCatalogue"), caches: t("tips.libraryKindPage.sectionCaches"), sources: t("tips.libraryKindPage.sectionSources") })}
      />
      {/* Only the section on screen is mounted: a catalogue opens streams and
          asks every node questions, and nobody is reading it from Sources. */}
      <div role="tabpanel">
        {section === "sources" ? sources : section === "catalogue" ? catalogue : extra?.content}
      </div>
    </div>
  );
}
