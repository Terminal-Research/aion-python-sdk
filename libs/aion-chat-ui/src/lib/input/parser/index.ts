import type { Part } from "@a2a-js/sdk";

import { EXTRACTORS } from "./extractors/index";
import { readFileAttachment } from "./extractors/filePathExtractor";
import { buildMessageParts as _buildMessageParts } from "./pipeline";

export type { DetectedSpan, PartExtractor } from "./types";
export { FileAttachmentError, readFileAttachment } from "./extractors/filePathExtractor";

/**
 * Builds the parts of an outbound message: the text with its `#` file mentions,
 * then one file part for each path in `files`, in order.
 *
 * @throws FileAttachmentError When a mentioned or listed file cannot be attached.
 */
export async function buildMessageParts(text: string, files: readonly string[] = []): Promise<Part[]> {
	const fileParts = files.map(readFileAttachment);
	return [...await _buildMessageParts(text, EXTRACTORS), ...fileParts];
}
