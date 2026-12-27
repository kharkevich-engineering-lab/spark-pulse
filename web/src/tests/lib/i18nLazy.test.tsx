/** Only the active language is fetched.
 *
 * English is bundled with the app (a component outside a provider speaks it);
 * French is a chunk of its own. A visitor who reads English never downloads it,
 * and one who reads French is shown nothing until it has arrived, never a
 * page of keys. A separate file, because the dictionaries are module state:
 * once French is loaded it stays loaded.
 */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import { I18nProvider, translate, useI18n } from "@/lib/i18n";

function Probe() {
  const { t, language } = useI18n();
  return <p data-testid="probe">{`${language}:${t("nav.settings")}`}</p>;
}

describe("the language that is loaded", () => {
  beforeEach(() => {
    localStorage.clear();
    vi.stubGlobal("navigator", { ...navigator, languages: [] });
    vi.spyOn(console, "warn").mockImplementation(() => {});
  });
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it("holds no French until somebody chooses it", () => {
    expect(translate("fr", "nav.settings")).toBe("nav.settings");
    expect(translate("en", "nav.settings")).toBe("Settings");
  });

  it("draws English at once, without waiting for any chunk", () => {
    render(
      <I18nProvider>
        <Probe />
      </I18nProvider>,
    );
    expect(screen.getByTestId("probe")).toHaveTextContent("en:Settings");
  });

  it("holds the page back for a stored French choice until its dictionary is in", async () => {
    localStorage.setItem("spark-pulse-lang", "fr");
    render(
      <I18nProvider>
        <Probe />
      </I18nProvider>,
    );
    // Nothing is drawn with keys in the meantime.
    expect(screen.queryByTestId("probe")).toBeNull();
    expect(await screen.findByText("fr:Paramètres")).toBeInTheDocument();
  });
});
