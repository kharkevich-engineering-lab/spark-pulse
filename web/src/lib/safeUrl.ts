/** A URL the page may show or link to, or null.
 *
 *  What a model server returns is shown as a picture, a player or a link only
 *  when it is `http:`, `https:`, `blob:` or a `data:` image; anything else
 *  (`javascript:` and the rest) is not a media URL, and the caller shows the
 *  plain text instead. */
export function safeMediaUrl(raw: string | null | undefined): string | null {
  if (!raw) return null;
  let parsed: URL;
  try {
    parsed = new URL(raw, window.location.href);
  } catch {
    return null;
  }
  if (parsed.protocol === "http:" || parsed.protocol === "https:" || parsed.protocol === "blob:") return parsed.href;
  if (parsed.protocol === "data:" && /^data:image\/[a-z0-9.+-]+(;[a-z0-9=.+-]+)*(;base64)?,/i.test(raw)) return raw;
  return null;
}

const IMAGE_TYPES = ["image/png", "image/jpeg", "image/webp", "image/gif", "image/bmp"];

/** A picture the server returned as base64, as a URL an `<img>` may load: the
 *  type must be one of the image types listed here (the list's own string is
 *  used) and the payload must be base64, or the answer is null. */
export function imageDataUrl(mime: string | null | undefined, base64: string): string | null {
  const type = IMAGE_TYPES.find((known) => known === (mime ?? "image/png"));
  if (!type || !/^[A-Za-z0-9+/=\s]*$/.test(base64)) return null;
  return safeMediaUrl(`data:${type};base64,${base64.replace(/\s/g, "")}`);
}
