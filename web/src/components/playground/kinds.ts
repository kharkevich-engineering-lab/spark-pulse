/** The kinds the Playground talks to: one entry each.
 *
 * A kind is its panel and nothing else here. The server holds the other half
 * (`tools/playground.py`'s `KINDS`). Video and music are long jobs and are not
 * listed: a run of those is shown in the picker with a line saying so.
 */

import type { ComponentType } from "react";
import ChatPanel from "./ChatPanel";
import DecisionPanel from "./DecisionPanel";
import EmbeddingPanel from "./EmbeddingPanel";
import ImagePanel from "./ImagePanel";
import SpeechPanel from "./SpeechPanel";
import TranscriptionPanel from "./TranscriptionPanel";
import type { PlaygroundRun } from "@/lib/playground";

export const PLAYGROUND_KINDS: Record<string, ComponentType<{ run: PlaygroundRun }>> = {
  chat: ChatPanel,
  embedding: EmbeddingPanel,
  decision: DecisionPanel,
  image: ImagePanel,
  speech: SpeechPanel,
  transcription: TranscriptionPanel,
};
