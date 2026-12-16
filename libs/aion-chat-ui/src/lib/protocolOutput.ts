import type { StreamResponse } from "@a2a-js/sdk";
import {
	Message,
	SendMessageResponse as SendMessageResponseSerializer,
	StreamResponse as StreamResponseSerializer,
	Task,
	TaskArtifactUpdateEvent,
	TaskStatusUpdateEvent
} from "@a2a-js/sdk";
import { stringify as stringifyYaml } from "yaml";

import {
	isMessage,
	isTask,
	isTaskArtifactUpdateEvent,
	isTaskStatusUpdateEvent,
	type StreamEvent
} from "./a2aProtocol.js";

function isRecord(value: unknown): value is Record<string, unknown> {
	return Boolean(value) && typeof value === "object" && !Array.isArray(value);
}

function isStreamResponse(value: unknown): value is StreamResponse {
	if (!isRecord(value) || !isRecord(value.payload)) {
		return false;
	}
	if (!("value" in value.payload)) {
		return false;
	}
	return ["task", "message", "statusUpdate", "artifactUpdate"].includes(
		String(value.payload.$case)
	);
}

function toProtocolJsonValue(value: unknown): unknown | undefined {
	if (isStreamResponse(value)) {
		return StreamResponseSerializer.toJSON(value);
	}
	if (isMessage(value)) {
		return Message.toJSON(value);
	}
	if (isTask(value)) {
		return Task.toJSON(value);
	}
	if (isTaskStatusUpdateEvent(value)) {
		return TaskStatusUpdateEvent.toJSON(value);
	}
	if (isTaskArtifactUpdateEvent(value)) {
		return TaskArtifactUpdateEvent.toJSON(value);
	}
	return undefined;
}

/**
 * The A2A `SendMessageResponse` JSON of what a `SendMessage` call returned: `{"task": …}`
 * or `{"message": …}`, with proto JSON names (`"TASK_STATE_FAILED"`, `"ROLE_AGENT"`,
 * `"parts": [{"text": …}]`) and empty fields left out, as the protocol answers.
 */
export function toSendMessageResponseJson(response: Task | Message): unknown {
	return SendMessageResponseSerializer.toJSON({
		payload: isMessage(response)
			? { $case: "message", value: response }
			: { $case: "task", value: response }
	});
}

/**
 * The A2A `StreamResponse` JSON of one stream event: `{"task": …}`, `{"message": …}`,
 * `{"statusUpdate": …}` or `{"artifactUpdate": …}`. A bare event is wrapped by its type.
 */
export function toStreamResponseJson(response: StreamResponse | StreamEvent): unknown {
	if (isStreamResponse(response)) {
		return StreamResponseSerializer.toJSON(response);
	}
	if (isMessage(response)) {
		return StreamResponseSerializer.toJSON({ payload: { $case: "message", value: response } });
	}
	if (isTask(response)) {
		return StreamResponseSerializer.toJSON({ payload: { $case: "task", value: response } });
	}
	if (isTaskStatusUpdateEvent(response)) {
		return StreamResponseSerializer.toJSON({ payload: { $case: "statusUpdate", value: response } });
	}
	return StreamResponseSerializer.toJSON({
		payload: { $case: "artifactUpdate", value: response as TaskArtifactUpdateEvent }
	});
}

function toPlainValue(value: unknown): unknown {
	const protocolJson = toProtocolJsonValue(value);
	if (protocolJson !== undefined) {
		return protocolJson;
	}
	try {
		return JSON.parse(JSON.stringify(value)) as unknown;
	} catch {
		return String(value);
	}
}

export function formatProtocolPayloadAsJson(payload: unknown): string {
	return JSON.stringify(toPlainValue(payload), null, 2);
}

export function formatProtocolPayload(payload: unknown): string {
	const yaml = stringifyYaml(toPlainValue(payload)).trimEnd();
	return `\`\`\`yaml\n${yaml}\n\`\`\``;
}
