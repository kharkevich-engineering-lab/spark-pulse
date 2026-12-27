/** StatsStreamNote: the reason a reading is frozen, in the operator's language. */

import { afterEach, describe, expect, it } from "vitest";
import { render, screen } from "@testing-library/react";
import StatsStreamNote from "@/components/StatsStreamNote";
import { I18nProvider } from "@/lib/i18n";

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

  it("words it in French, with no English from the hook", async () => {
    localStorage.setItem("spark-pulse-lang", "fr");
    render(
      <I18nProvider>
        <StatsStreamNote stats={{ stale: true, streamError: { code: "lost", at: "10:00:00" } }} />
      </I18nProvider>,
    );
    // The French dictionary is loaded when the language asks for it.
    expect(await screen.findByText(/Les mesures en direct se sont arrêtées\..*perdue.*10:00:00/)).toBeInTheDocument();
    expect(screen.queryByText(/Connection|Last update/)).toBeNull();
  });
});
