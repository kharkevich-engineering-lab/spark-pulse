/** Copy text, on whatever origin the page was opened from.
 *
 * `navigator.clipboard` exists only in a secure context, and a control plane
 * on a LAN is usually opened at `http://192.168.x.x:8100`, which is not one:
 * there the property is simply undefined. `execCommand("copy")` is deprecated
 * and is also the only copy a browser allows on such a page, so it is the
 * fallback rather than an apology.
 */

function copyBySelection(text: string): boolean {
  const focused = document.activeElement instanceof HTMLElement ? document.activeElement : null;
  const area = document.createElement("textarea");
  area.value = text;
  area.readOnly = true;
  area.setAttribute("aria-hidden", "true");
  area.style.cssText = "position:fixed;top:0;left:0;opacity:0;pointer-events:none;font-size:16px";
  // Inside the open dialog when there is one: its focus trap would take the
  // focus back from anything outside it before the copy ran.
  (focused?.closest('[role="dialog"]') ?? document.body).appendChild(area);
  try {
    area.focus({ preventScroll: true });
    area.select();
    return document.execCommand("copy");
  } catch {
    return false;
  } finally {
    area.remove();
    focused?.focus({ preventScroll: true });
  }
}

/** Whether `text` is on the clipboard now. Never throws. */
export async function copyText(text: string): Promise<boolean> {
  if (navigator.clipboard) {
    try {
      await navigator.clipboard.writeText(text);
      return true;
    } catch {
      // Refused (no permission, an unfocused page): the selection may still work.
    }
  }
  return copyBySelection(text);
}
