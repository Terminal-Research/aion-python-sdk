import type { AgentSourceRecord } from "./agents/model.js";

export type RequestMode = "send-message" | "streaming-message";
export type ResponseMode = "message-output" | "a2a-protocol";

export interface ChatModeSettings {
	requestMode: RequestMode;
	responseMode: ResponseMode;
}

export interface SlashCommandOption<TValue extends string> {
	value: TValue;
	label: string;
	description: string;
}

export interface SlashCommandDefinition<TValue extends string> {
	id: string;
	label: string;
	description: string;
	title: string;
	subtitle: string;
	options: readonly SlashCommandOption<TValue>[];
}

export const DEFAULT_CHAT_MODE_SETTINGS: ChatModeSettings = {
	requestMode: "send-message",
	responseMode: "message-output"
};

export const REQUEST_MODE_OPTIONS: readonly SlashCommandOption<RequestMode>[] = [
	{
		value: "send-message",
		label: "Send message",
		description: "Send a synchronous request and wait for a single reply."
	},
	{
		value: "streaming-message",
		label: "Streaming message",
		description: "Send a streaming request and render incremental events as they arrive."
	}
] as const;

export const RESPONSE_MODE_OPTIONS: readonly SlashCommandOption<ResponseMode>[] = [
	{
		value: "message-output",
		label: "Message output",
		description: "Render the agent message output instead of raw protocol events."
	},
	{
		value: "a2a-protocol",
		label: "A2A protocol",
		description: "Render raw A2A protocol payloads as YAML."
	}
] as const;

export const SLASH_COMMANDS = [
	{
		id: "workspace",
		label: "/workspace",
		description: "Choose the workspace whose agents to browse.",
		title: "Workspace",
		subtitle: "Select a workspace by name or ID.",
		options: []
	},
	{
		id: "session",
		label: "/session",
		description: "Retry guest authentication or explicitly replace a guest session.",
		title: "Guest Session",
		subtitle: "Use /session retry <source-key> or /session new <source-key>. New sessions lose access to previous conversations.",
		options: []
	},
	{
		id: "clear",
		label: "/clear",
		description: "Clear terminal output and start a fresh chat context.",
		title: "Clear Terminal",
		subtitle: "Clear terminal output and start a fresh chat context.",
		options: []
	},
	{
		id: "copy",
		label: "/copy",
		description: "Copy the last agent response to the clipboard.",
		title: "Copy Response",
		subtitle: "Copy the last agent response to the clipboard.",
		options: []
	},
	{
		id: "login",
		label: "/login",
		description: "Authenticate Aion Chat with your Aion account.",
		title: "Login",
		subtitle: "Authenticate Aion Chat with your Aion account.",
		options: []
	},
	{
		id: "exit",
		label: "/exit",
		description: "Exit Aion Chat.",
		title: "Exit",
		subtitle: "Exit Aion Chat.",
		options: []
	},
	{
		id: "request",
		label: "/request",
		description: "Choose how Aion Chat sends requests to the agents.",
		title: "Request Mode",
		subtitle: "Choose how Aion Chat sends requests to the agents.",
		options: REQUEST_MODE_OPTIONS
	},
	{
		id: "response",
		label: "/response",
		description: "Choose how Aion Chat renders responses from the agents.",
		title: "Response Mode",
		subtitle: "Choose how Aion Chat renders responses from the agents.",
		options: RESPONSE_MODE_OPTIONS
	},
	{
		id: "sources",
		label: "/sources",
		description: "Show configured agent discovery sources.",
		title: "Agent Sources",
		subtitle: "Show configured agent discovery sources.",
		options: []
	}
] as const satisfies readonly SlashCommandDefinition<string>[];

export type SlashCommandId = (typeof SLASH_COMMANDS)[number]["id"];

const AGENT_SOURCES_REFRESH_NOTE =
	"Registry sources update when Aion Chat starts and whenever /sources or /clear is run.";

function formatAgentSource(source: AgentSourceRecord): string {
	return [
		source.sourceKey,
		`Type: ${source.type}`,
		`Description: ${source.description}`,
		`URL: ${source.url}`,
		`Status: ${source.status ?? "unchecked"}`,
		source.lastError ? `Reason: ${source.lastError}` : undefined
	]
		.filter(Boolean)
		.join("\n");
}

export function formatAgentSourcesList(
	sources: readonly AgentSourceRecord[]
): string {
	return [
		"Agent sources",
		sources.map(formatAgentSource).join("\n\n"),
		AGENT_SOURCES_REFRESH_NOTE
	].join("\n\n");
}

export function getRequestModeLabel(mode: RequestMode): string {
	return REQUEST_MODE_OPTIONS.find((option) => option.value === mode)?.label ?? "Send message";
}

export function getResponseModeLabel(mode: ResponseMode): string {
	return (
		RESPONSE_MODE_OPTIONS.find((option) => option.value === mode)?.label ?? "Message output"
	);
}

export function getLeadingSlashQuery(draft: string): string | undefined {
	const trimmedStartIndex = draft.search(/\S/u);
	if (trimmedStartIndex === -1) {
		return undefined;
	}

	const trimmedDraft = draft.slice(trimmedStartIndex);
	if (!trimmedDraft.startsWith("/")) {
		return undefined;
	}

	return trimmedDraft.slice(1);
}

export function clearLeadingSlashDraft(draft: string): string {
	const trimmedStartIndex = draft.search(/\S/u);
	if (trimmedStartIndex === -1) {
		return "";
	}

	const trimmedDraft = draft.slice(trimmedStartIndex);
	if (!trimmedDraft.startsWith("/")) {
		return draft;
	}

	return draft.slice(0, trimmedStartIndex);
}

export function getSlashCommandById(
	commandId: SlashCommandId | undefined
): SlashCommandDefinition<string> | undefined {
	return SLASH_COMMANDS.find((command) => command.id === commandId);
}

export function filterSlashCommands(query: string | undefined): SlashCommandDefinition<string>[] {
	if (query === undefined) {
		return [];
	}

	const normalizedQuery = query.trim().toLowerCase();

	return [...SLASH_COMMANDS]
		.sort((left, right) => left.label.localeCompare(right.label))
		.filter((command) =>
			normalizedQuery.length === 0
				? true
				: command.label.slice(1).toLowerCase().startsWith(normalizedQuery)
		);
}

/**
 * How a typed command that names no listed command reads, or the outcome of
 * parsing one the chat runs from its text.
 *
 * `runnable` is a command Enter runs, arguments included; `invalid` carries
 * what Enter would say about its arguments.
 */
export type TypedSlashCommand = "runnable" | { invalid: string } | undefined;

/**
 * The line the command menu shows when no command in it matches the draft, so
 * that Enter's outcome is visible before it is pressed: a command that runs
 * from its text, a known command with arguments it does not take, or a name
 * that is no command at all. Undefined while the menu lists commands, and for
 * a command the chat runs but keeps out of the menu, such as `/env`: the hint
 * speaks only of the commands the menu offers.
 *
 * @param draft The composer's draft, a slash command.
 * @param typed How the chat parses the draft as a command it runs from its text.
 */
export function describeUnlistedSlashCommand(draft: string, typed: TypedSlashCommand): string | undefined {
	const query = getLeadingSlashQuery(draft);
	if (query === undefined || filterSlashCommands(query).length > 0) return undefined;
	const name = query.trim().split(/\s+/u)[0] ?? "";
	const command = SLASH_COMMANDS.find((candidate) => candidate.label.slice(1).toLowerCase() === name.toLowerCase());
	if (typed !== undefined) {
		if (!command) return undefined;
		return typed === "runnable" ? `Enter runs ${command.label}.` : typed.invalid;
	}
	if (command?.id === "session") return "Use /session retry <source-key> or /session new <source-key>.";
	if (command) return `${command.label} takes no arguments.`;
	return `No command /${name}. Esc clears it.`;
}
