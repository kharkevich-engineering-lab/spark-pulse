import { describe, it, expect } from "vitest";
import { imageDataUrl, safeMediaUrl } from "@/lib/safeUrl";

describe("safeMediaUrl", () => {
  it("lets http, https, blob and a data image through", () => {
    expect(safeMediaUrl("https://example.org/a.png")).toBe("https://example.org/a.png");
    expect(safeMediaUrl("http://example.org/a.png")).toBe("http://example.org/a.png");
    expect(safeMediaUrl("blob:http://localhost/1234")).toBe("blob:http://localhost/1234");
    expect(safeMediaUrl("data:image/png;base64,AAAA")).toBe("data:image/png;base64,AAAA");
  });

  it("refuses everything else", () => {
    expect(safeMediaUrl("javascript:alert(1)")).toBeNull();
    expect(safeMediaUrl("data:text/html;base64,AAAA")).toBeNull();
    expect(safeMediaUrl("file:///etc/passwd")).toBeNull();
    expect(safeMediaUrl("")).toBeNull();
    expect(safeMediaUrl(null)).toBeNull();
  });
});

describe("imageDataUrl", () => {
  it("makes a data URL of a known image type and of base64 only", () => {
    expect(imageDataUrl("image/png", "AAAA")).toBe("data:image/png;base64,AAAA");
    expect(imageDataUrl(null, "AAAA")).toBe("data:image/png;base64,AAAA");
  });

  it("refuses another type, or a payload that is not base64", () => {
    expect(imageDataUrl("text/html", "AAAA")).toBeNull();
    expect(imageDataUrl("image/png;x=y", "AAAA")).toBeNull();
    expect(imageDataUrl("image/png", "A\"onerror=")).toBeNull();
  });
});
