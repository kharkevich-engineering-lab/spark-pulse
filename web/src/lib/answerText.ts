/** An answer's text split into prose and fenced code, by plain text parsing.
 *
 * No HTML is parsed and nothing is rendered as markup: a segment is a string and
 * the page draws it as text, a code segment in a monospace block. A fence still
 * open (the stream is mid-way) is code to the end.
 */

export interface AnswerSegment {
  kind: "text" | "code";
  text: string;
  /** The word after the opening fence, if any. */
  language: string;
}

const FENCE = /^ {0,3}```([^\n`]*)$/;

export function splitFences(text: string): AnswerSegment[] {
  const out: AnswerSegment[] = [];
  let kind: "text" | "code" = "text";
  let language = "";
  let lines: string[] = [];
  const close = () => {
    const body = lines.join("\n");
    if (kind === "code" || body.length) out.push({ kind, text: body, language });
    lines = [];
  };
  for (const line of text.split("\n")) {
    const fence = FENCE.exec(line);
    if (fence && kind === "text") {
      close();
      kind = "code";
      language = fence[1].trim().split(/\s+/)[0] ?? "";
    } else if (line.trim() === "```" && kind === "code") {
      close();
      kind = "text";
      language = "";
    } else {
      lines.push(line);
    }
  }
  close();
  return out;
}
