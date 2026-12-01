import { chmodSync, mkdirSync, mkdtempSync, readFileSync, rmSync, statSync, writeFileSync } from "node:fs";
import os from "node:os";
import path from "node:path";

import type { Message } from "@a2a-js/sdk";
import { Role } from "@a2a-js/sdk";
import { afterEach, describe, expect, it } from "vitest";

import {
	copyContextSession,
	loadMostRecentSession,
	resolveSessionFilePath,
	saveCompletedExchange
} from "../src/lib/agents/sessionStore.js";
import { makeTextPart } from "../src/lib/a2aProtocol.js";

const tempDirectories: string[] = [];

afterEach(() => {
	for (const directory of tempDirectories.splice(0)) {
		rmSync(directory, { recursive: true, force: true });
	}
});

function buildMessage(messageId: string, role: "user" | "agent"): Message {
	return {
		messageId,
		contextId: "",
		taskId: "",
		role: role === "agent" ? Role.ROLE_AGENT : Role.ROLE_USER,
		parts: [makeTextPart(`${role} text`)],
		metadata: undefined,
		extensions: [],
		referenceTaskIds: []
	};
}

describe("sessionStore", () => {
	it("keeps each conversation's file readable by its owner alone, a file saved before included", () => {
		const directory = mkdtempSync(path.join(os.tmpdir(), "chat2-sessions-"));
		tempDirectories.push(directory);
		const sessionsDirectory = path.join(directory, "sessions");
		const agentKey = "default-localhost-8000:command-agent";
		const earlier = resolveSessionFilePath("development", agentKey, "ctx_earlier", sessionsDirectory);
		mkdirSync(path.dirname(earlier), { recursive: true });
		writeFileSync(earlier, JSON.stringify({ schemaVersion: 1 }));
		chmodSync(earlier, 0o644);
		const snapshot = (contextId: string) => ({
			environment: "development" as const, agentKey, contextId,
			messages: [buildMessage(`user-${contextId}`, "user")]
		});

		saveCompletedExchange(snapshot("ctx_new"), sessionsDirectory);
		saveCompletedExchange(snapshot("ctx_earlier"), sessionsDirectory);
		const fresh = resolveSessionFilePath("development", agentKey, "ctx_new", sessionsDirectory);
		const stored = JSON.parse(readFileSync(fresh, "utf8"));
		copyContextSession(stored, "default-localhost-8000:other-agent", sessionsDirectory);
		const copied = resolveSessionFilePath("development", "default-localhost-8000:other-agent", "ctx_new", sessionsDirectory);

		for (const filePath of [fresh, earlier, copied]) {
			expect(statSync(filePath).mode & 0o777).toBe(0o600);
		}
		expect(statSync(path.dirname(copied)).mode & 0o777).toBe(0o700);
	});

	it("stores completed exchanges in environment and agent-key scoped files", () => {
		const directory = mkdtempSync(path.join(os.tmpdir(), "chat2-sessions-"));
		tempDirectories.push(directory);
		const sessionsDirectory = path.join(directory, "sessions");

		expect(
			saveCompletedExchange(
				{
					environment: "development",
					agentKey: "default-localhost-8000:command-agent",
					contextId: "ctx_123",
					chatSessionId: "chat-session-1",
					chatSessionLogPath: "/tmp/aion/chat-session-logs/run.jsonl",
					lastTaskId: "task_1",
					messages: [buildMessage("user-1", "user"), buildMessage("agent-1", "agent")]
				},
				sessionsDirectory
			)
		).toBeUndefined();

		const filePath = resolveSessionFilePath(
			"development",
			"default-localhost-8000:command-agent",
			"ctx_123",
			sessionsDirectory
		);
		const stored = JSON.parse(readFileSync(filePath, "utf8"));
		expect(stored).toMatchObject({
			schemaVersion: 1,
			environment: "development",
			agentKey: "default-localhost-8000:command-agent",
			contextId: "ctx_123",
			chatSessionId: "chat-session-1",
			chatSessionLogPath: "/tmp/aion/chat-session-logs/run.jsonl",
			localTurnCount: 1,
			lastTaskId: "task_1"
		});
		expect(stored.messages).toHaveLength(2);
	});

	it("loads the most recently updated session for an agent", () => {
		const directory = mkdtempSync(path.join(os.tmpdir(), "chat2-sessions-"));
		tempDirectories.push(directory);
		const sessionsDirectory = path.join(directory, "sessions");

		saveCompletedExchange(
			{
				environment: "production",
				agentKey: "agent",
				contextId: "ctx_old",
				messages: [buildMessage("old", "user")]
			},
			sessionsDirectory
		);
		saveCompletedExchange(
			{
				environment: "production",
				agentKey: "agent",
				contextId: "ctx_new",
				messages: [buildMessage("new", "user")]
			},
			sessionsDirectory
		);

		const loaded = loadMostRecentSession("production", "agent", sessionsDirectory);
		expect(loaded?.contextId).toBe("ctx_new");
		expect(loaded?.chatSessionId).toBeUndefined();
		expect(loaded?.chatSessionLogPath).toBeUndefined();
	});
});
