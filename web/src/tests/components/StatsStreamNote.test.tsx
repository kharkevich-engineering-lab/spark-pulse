/** StatsStreamNote: the reason a reading is frozen, in the operator's language. */

import { afterEach, describe, expect, it } from "vitest";
import { render, screen } from "@testing-library/react";
import StatsStreamNote from "@/components/StatsStreamNote";
import { I18nProvider, loadLanguage } from "@/lib/i18n";

// French is fetched on demand, so a test that renders it has to have it first.
await loadLanguage("fr");

afterEach(() => localStorage.clear());

describe("StatsStreamNote", () => {
  it("says nothing while the readings arrive", () => {
    const { container } = render(
      <I18nProvider>
        <StatsStreamNote stats={{ stale: false, streamError: null }} />
      </I18nProvider>,
    );
    expect(container).toBeEmptyDOMElement();
  });

  it("words each problem from its code, in English", () => {
    render(
      <I18nProvider>
        <StatsStreamNote stats={{ stale: true, streamError: { code: "refused" } }} />
      </I18nProvider>,
    );
    expect(screen.getByText(/Live readings stopped\..*refused the live connection/)).toBeInTheDocument();
  });

  it("words it in French, with no English from the hook", () => {
    localStorage.setItem("spark-pulse-lang", "fr");
    render(
      <I18nProvider>
        <StatsStreamNote stats={{ stale: true, streamError: { code: "lost", at: "10:00:00" } }} />
      </I18nProvider>,
    );
    expect(screen.getByText(/Les mesures en direct se sont arrêtées\..*perdue.*10:00:00/)).toBeInTheDocument();
    expect(screen.queryByText(/Connection|Last update/)).toBeNull();
  });
});
