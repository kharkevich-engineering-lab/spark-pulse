// What the pages say about themselves to search engines, as JSON-LD
// (schema.org). Only what is true and on the page: no ratings, no counts.
import { SITE, BASE_PREFIX, REPO_URL, PYPI_URL } from "../site.config.mjs";
import { DESCRIPTION } from "./agents.mjs";

const HOME = `${SITE}${BASE_PREFIX}/`;
const ORG = { "@type": "Organization", "@id": `${HOME}#org`, name: "Kharkevich Engineering Lab", url: "https://kharkevich.com" };

/** Safe inside a <script>: a `<` in the data cannot close it. */
export const asScript = (data) => JSON.stringify(data).replace(/</g, "\\u003c");

export function landingData(features) {
  return {
    "@context": "https://schema.org",
    "@graph": [
      { ...ORG, sameAs: ["https://github.com/kharkevich-engineering-lab"] },
      { "@type": "WebSite", "@id": `${HOME}#site`, name: "Spark Pulse", url: HOME, description: DESCRIPTION, inLanguage: "en", publisher: { "@id": ORG["@id"] } },
      {
        "@type": "SoftwareApplication",
        "@id": `${HOME}#app`,
        name: "Spark Pulse",
        description: DESCRIPTION,
        url: HOME,
        image: `${HOME}og.png`,
        applicationCategory: "DeveloperApplication",
        operatingSystem: "Linux, macOS",
        softwareRequirements: "Python 3.10 or later",
        license: "https://opensource.org/licenses/MIT",
        isAccessibleForFree: true,
        offers: { "@type": "Offer", price: "0", priceCurrency: "USD" },
        downloadUrl: PYPI_URL,
        installUrl: `${HOME}docs/guide/getting-started/`,
        softwareHelp: { "@type": "CreativeWork", url: `${HOME}docs/` },
        featureList: features,
        sameAs: [REPO_URL, PYPI_URL],
        author: { "@id": ORG["@id"] },
        publisher: { "@id": ORG["@id"] },
      },
    ],
  };
}

export function articleData({ id, title, description, updated }) {
  const url = `${HOME}${id}/`;
  const crumbs = [["Spark Pulse", HOME], ["Documentation", `${HOME}docs/`], ...(id === "docs" ? [] : [[title, url]])];
  return {
    "@context": "https://schema.org",
    "@graph": [
      {
        "@type": "TechArticle",
        headline: title,
        ...(description && { description }),
        url,
        inLanguage: "en",
        image: `${HOME}og.png`,
        ...(updated && { dateModified: updated.toISOString() }),
        about: { "@type": "SoftwareApplication", "@id": `${HOME}#app`, name: "Spark Pulse" },
        author: ORG,
        publisher: ORG,
      },
      {
        "@type": "BreadcrumbList",
        itemListElement: crumbs.map(([name, item], i) => ({ "@type": "ListItem", position: i + 1, name, item })),
      },
    ],
  };
}
