import { mkdirSync, readFileSync, writeFileSync } from "node:fs";
import os from "node:os";
import path from "node:path";

import {
	type AionEnvironmentId,
	AION_ENVIRONMENT_IDS,
	DEFAULT_AION_ENVIRONMENT_ID,
	isAionEnvironmentId,
	getControlPlaneApiBaseUrl,
	normalizeControlPlaneOrigin
} from "./environment.js";
import {
	type ChatModeSettings,
	DEFAULT_CHAT_MODE_SETTINGS
} from "./slashCommands.js";
import {
	type AgentRecord,
	type AgentSourceRecord,
	createDefaultLocalAgentSource,
	createDefaultRegistryAgentSource
} from "./agents/model.js";

import { normalizeRegistryPreferences, type RegistryAccountPreference } from "./workspaces.js";

interface ChatEnvironmentSettingsFile {
	registryAccounts?: Record<string, RegistryAccountPreference>;
	controlPlaneOrigin?: string;
	requestMode?: string;
	responseMode?: string;
	selectedAgentId?: string | null;
	selectedAgentKey?: string | null;
	agentSources?: Record<string, Partial<AgentSourceRecord>>;
	agents?: Record<string, Partial<AgentRecord>>;
}

interface ChatSettingsFile {
	selectedEnvironment?: string;
	environments?: Partial<Record<AionEnvironmentId, ChatEnvironmentSettingsFile>>;
	requestMode?: string;
	responseMode?: string;
	updateCheck?: {
		skippedVersion?: string;
		[key: string]: unknown;
	};
	[key: string]: unknown;
}

export interface ChatEnvironmentSettings extends ChatModeSettings {
	registryAccounts?: Record<string, RegistryAccountPreference>;
	controlPlaneOrigin?: string;
	selectedAgentId?: string;
	selectedAgentKey?: string;
	agentSources: Record<string, AgentSourceRecord>;
	agents: Record<string, AgentRecord>;
}

export interface ChatSettings {
	selectedEnvironment: AionEnvironmentId;
	environments: Record<AionEnvironmentId, ChatEnvironmentSettings>;
}

export interface ChatSettingsLoadResult {
	settings: ChatSettings;
	warning?: string;
}

export interface ChatModeSettingsLoadResult {
	settings: ChatModeSettings;
	warning?: string;
}

function isRequestMode(value: string | undefined): value is ChatModeSettings["requestMode"] {
	return value === "send-message" || value === "streaming-message";
}

function isResponseMode(value: string | undefined): value is ChatModeSettings["responseMode"] {
	return value === "message-output" || value === "a2a-protocol";
}

function defaultEnvironmentSettings(
	environmentId: AionEnvironmentId
): ChatEnvironmentSettings {
	const defaultSource = createDefaultLocalAgentSource();
	const registrySource = createDefaultRegistryAgentSource(environmentId);
	return {
		...DEFAULT_CHAT_MODE_SETTINGS,
		agentSources: {
			[defaultSource.sourceKey]: defaultSource,
			[registrySource.sourceKey]: registrySource
		},
		agents: {}
	};
}

function isObject(value: unknown): value is Record<string, unknown> {
	return Boolean(value) && typeof value === "object" && !Array.isArray(value);
}

function normalizeAgentSourceRecord(
	key: string,
	value: Partial<AgentSourceRecord> | undefined,
	fallback?: AgentSourceRecord
): AgentSourceRecord | undefined {
	if (!value && !fallback) {
		return undefined;
	}
	const source = value ?? {};
	const sourceKey =
		typeof source.sourceKey === "string" && source.sourceKey.trim()
			? source.sourceKey
			: (fallback?.sourceKey ?? key);
	const type =
		source.type === "manifest" || source.type === "agentCard" || source.type === "registry"
			? source.type
			: (fallback?.type ?? "manifest");
	const url =
		typeof source.url === "string" && source.url.trim()
			? source.url
			: fallback?.url;
	const description =
		typeof source.description === "string" && source.description.trim()
			? source.description
			: (fallback?.description ?? sourceKey);
	if (!url) {
		return undefined;
	}

	return {
		sourceKey,
		type,
		url,
		description,
		enabled: typeof source.enabled === "boolean" ? source.enabled : (fallback?.enabled ?? true),
		...(source.isDefault ?? fallback?.isDefault
			? { isDefault: source.isDefault ?? fallback?.isDefault }
			: {}),
		...(source.status === "unchecked" ||
		source.status === "available" ||
		source.status === "unavailable"
			? { status: source.status }
			: fallback?.status
				? { status: fallback.status }
				: {}),
		...(typeof source.lastCheckedAt === "string"
			? { lastCheckedAt: source.lastCheckedAt }
			: fallback?.lastCheckedAt
				? { lastCheckedAt: fallback.lastCheckedAt }
				: {}),
		...(typeof source.lastError === "string"
			? { lastError: source.lastError }
			: fallback?.lastError
				? { lastError: fallback.lastError }
				: {})
	};
}

function normalizeAgentRecord(
	key: string,
	value: Partial<AgentRecord> | undefined
): AgentRecord | undefined {
	if (!value) {
		return undefined;
	}
	const agentKey =
		typeof value.agentKey === "string" && value.agentKey.trim()
			? value.agentKey
			: key;
	if (
		typeof value.sourceKey !== "string" ||
		!value.sourceKey.trim() ||
		typeof value.agentCardUrl !== "string" ||
		!value.agentCardUrl.trim() ||
		typeof value.lastSeenAt !== "string" ||
		!value.lastSeenAt.trim()
	) {
		return undefined;
	}

	return {
		agentKey,
		...(typeof value.agentId === "string" && value.agentId.trim()
			? { agentId: value.agentId }
			: {}),
		sourceKey: value.sourceKey,
		agentCardUrl: value.agentCardUrl,
		...(typeof value.agentCardName === "string" && value.agentCardName.trim()
			? { agentCardName: value.agentCardName }
			: {}),
		...(typeof value.agentHandle === "string" && value.agentHandle.trim()
			? { agentHandle: value.agentHandle }
			: {}),
		lastSeenAt: value.lastSeenAt,
		...(typeof value.lastLoadedAt === "string" && value.lastLoadedAt.trim()
			? { lastLoadedAt: value.lastLoadedAt }
			: {}),
		...(value.status === "available" || value.status === "unavailable"
			? { status: value.status }
			: {}),
		...(typeof value.activeContextId === "string" && value.activeContextId.trim()
			? { activeContextId: value.activeContextId }
			: {}),
		...(typeof value.credentialScope === "string" ? { credentialScope: value.credentialScope } : {})
	};
}

function defaultSettings(): ChatSettings {
	return {
		selectedEnvironment: DEFAULT_AION_ENVIRONMENT_ID,
		environments: Object.fromEntries(
			AION_ENVIRONMENT_IDS.map((id) => [id, defaultEnvironmentSettings(id)])
		) as Record<AionEnvironmentId, ChatEnvironmentSettings>
	};
}

function normalizeEnvironmentSettings(
	value: ChatEnvironmentSettingsFile | undefined,
	fallback: ChatEnvironmentSettings,
	environmentId: AionEnvironmentId
): ChatEnvironmentSettings {
	const controlPlaneOrigin = normalizeControlPlaneOrigin(environmentId, value?.controlPlaneOrigin);
	const requestMode = isRequestMode(value?.requestMode)
		? value.requestMode
		: fallback.requestMode;
	const responseMode = isResponseMode(value?.responseMode)
		? value.responseMode
		: fallback.responseMode;
	const selectedAgentId =
		typeof value?.selectedAgentId === "string" && value.selectedAgentId.trim()
			? value.selectedAgentId
			: undefined;
	const selectedAgentKey =
		typeof value?.selectedAgentKey === "string" && value.selectedAgentKey.trim()
			? value.selectedAgentKey
			: undefined;
	const agentSources: Record<string, AgentSourceRecord> = {};
	for (const [key, fallbackSource] of Object.entries(fallback.agentSources)) {
		const normalized = normalizeAgentSourceRecord(
			key,
			value?.agentSources?.[key],
			fallbackSource
		);
		if (normalized) {
			agentSources[normalized.sourceKey] = normalized;
		}
	}
	for (const [key, source] of Object.entries(value?.agentSources ?? {})) {
		const normalized = normalizeAgentSourceRecord(key, source);
		if (normalized) {
			agentSources[normalized.sourceKey] = normalized;
		}
	}
	const registry = createDefaultRegistryAgentSource(environmentId, controlPlaneOrigin);
	agentSources[registry.sourceKey] = { ...registry, ...agentSources[registry.sourceKey], url: registry.url };
	const agents: Record<string, AgentRecord> = {};
	for (const [key, agent] of Object.entries(value?.agents ?? {})) {
		const normalized = normalizeAgentRecord(key, agent);
		if (normalized) {
			agents[normalized.agentKey] = normalized;
		}
	}

	const registryAccounts = normalizeRegistryPreferences(value?.registryAccounts);
	return {
		...(registryAccounts ? { registryAccounts } : {}),
		requestMode,
		responseMode,
		...(controlPlaneOrigin ? { controlPlaneOrigin } : {}),
		...(selectedAgentId ? { selectedAgentId } : {}),
		...(selectedAgentKey ? { selectedAgentKey } : {}),
		agentSources,
		agents
	};
}

function normalizeSettings(parsed: ChatSettingsFile): {
	settings: ChatSettings;
	warning?: string;
} {
	const defaults = defaultSettings();
	const selectedEnvironment = isAionEnvironmentId(parsed.selectedEnvironment)
		? parsed.selectedEnvironment
		: DEFAULT_AION_ENVIRONMENT_ID;
	const legacyFallback = normalizeEnvironmentSettings(
		{
			requestMode: parsed.requestMode,
			responseMode: parsed.responseMode
		},
		defaults.environments[selectedEnvironment],
		selectedEnvironment
	);
	const environments = Object.fromEntries(
		AION_ENVIRONMENT_IDS.map((id) => [
			id,
			normalizeEnvironmentSettings(
				parsed.environments?.[id],
				id === selectedEnvironment ? legacyFallback : defaults.environments[id],
				id
			)
		])
	) as Record<AionEnvironmentId, ChatEnvironmentSettings>;
	const hadInvalidEnvironment =
		parsed.selectedEnvironment !== undefined &&
		!isAionEnvironmentId(parsed.selectedEnvironment);

	return {
		settings: {
			selectedEnvironment,
			environments
		},
		...(hadInvalidEnvironment
			? {
					warning:
						"chat2 ignored an invalid saved environment and restored production."
				}
			: {})
	};
}

function readRawSettings(settingsPath: string): ChatSettingsFile | undefined {
	try {
		return JSON.parse(readFileSync(settingsPath, "utf8")) as ChatSettingsFile;
	} catch {
		return undefined;
	}
}

function serializeSettings(
	settings: ChatSettings,
	rawSettings: ChatSettingsFile | undefined
): ChatSettingsFile {
	const {
		selectedEnvironment: _selectedEnvironment,
		environments: _environments,
		requestMode: _requestMode,
		responseMode: _responseMode,
		...unknownFields
	} = rawSettings ?? {};

	return {
		...unknownFields,
		selectedEnvironment: settings.selectedEnvironment,
		environments: settings.environments
	};
}

export function resolveChatSettingsPath(
	env: NodeJS.ProcessEnv = process.env,
	homeDirectory = os.homedir()
): string {
	return path.join(resolveAionConfigDirectory(env, homeDirectory), "chat2.json");
}

export function resolveAionConfigDirectory(
	env: NodeJS.ProcessEnv = process.env,
	homeDirectory = os.homedir()
): string {
	const configHome = env.XDG_CONFIG_HOME || path.join(homeDirectory, ".config");
	return path.join(configHome, "aion");
}

export function loadChatSettings(
	settingsPath = resolveChatSettingsPath()
): ChatSettingsLoadResult {
	try {
		const raw = readFileSync(settingsPath, "utf8");
		const parsed = JSON.parse(raw) as ChatSettingsFile;
		return normalizeSettings(parsed);
	} catch (error) {
		const message = error instanceof Error ? error.message : String(error);
		if (message.includes("ENOENT")) {
			return {
				settings: defaultSettings()
			};
		}

		return {
			settings: defaultSettings(),
			warning: `chat2 could not load saved settings: ${message}`
		};
	}
}

export function saveChatSettings(
	settings: ChatSettings,
	settingsPath = resolveChatSettingsPath()
): string | undefined {
	try {
		const rawSettings = readRawSettings(settingsPath);
		const serialized = serializeSettings(settings, rawSettings);
		mkdirSync(path.dirname(settingsPath), { recursive: true });
		writeFileSync(
			settingsPath,
			`${JSON.stringify(serialized, null, 2)}\n`,
			"utf8"
		);
		return undefined;
	} catch (error) {
		return `chat2 could not save settings: ${
			error instanceof Error ? error.message : String(error)
		}`;
	}
}

export function clearAgentActiveContext(
	settings: ChatSettings,
	environmentId: AionEnvironmentId,
	agentKey: string | undefined
): ChatSettings {
	if (!agentKey) {
		return settings;
	}

	const environmentSettings = settings.environments[environmentId];
	const agent = environmentSettings.agents[agentKey];
	if (!agent?.activeContextId) {
		return settings;
	}

	const { activeContextId: _activeContextId, ...agentWithoutContext } = agent;
	return {
		...settings,
		environments: {
			...settings.environments,
			[environmentId]: {
				...environmentSettings,
				agents: {
					...environmentSettings.agents,
					[agentKey]: agentWithoutContext
				}
			}
		}
	};
}

export function loadSkippedUpdateVersion(
	settingsPath = resolveChatSettingsPath()
): string | undefined {
	const rawSettings = readRawSettings(settingsPath);
	const skippedVersion = rawSettings?.updateCheck?.skippedVersion;
	return typeof skippedVersion === "string" && skippedVersion.trim()
		? skippedVersion.trim()
		: undefined;
}

export function saveSkippedUpdateVersion(
	version: string,
	settingsPath = resolveChatSettingsPath()
): string | undefined {
	try {
		const rawSettings = readRawSettings(settingsPath);
		const { settings } = loadChatSettings(settingsPath);
		const serialized = serializeSettings(settings, rawSettings);
		serialized.updateCheck = {
			...(isObject(rawSettings?.updateCheck) ? rawSettings.updateCheck : {}),
			skippedVersion: version
		};
		mkdirSync(path.dirname(settingsPath), { recursive: true });
		writeFileSync(
			settingsPath,
			`${JSON.stringify(serialized, null, 2)}\n`,
			"utf8"
		);
		return undefined;
	} catch (error) {
		return `chat2 could not save update settings: ${
			error instanceof Error ? error.message : String(error)
		}`;
	}
}

export function updateChatSettings(
	update: (settings: ChatSettings) => ChatSettings,
	settingsPath = resolveChatSettingsPath()
): string | undefined {
	const { settings } = loadChatSettings(settingsPath);
	return saveChatSettings(update(settings), settingsPath);
}

/** Set the default for this account and API origin, preserving its per-workspace agent selections. */
export function selectLoginWorkspace(
	settings: ChatSettings, environmentId: AionEnvironmentId, workspace: { accountScope: string; id: string }
): ChatSettings {
	const environment = settings.environments[environmentId];
	const accounts = environment.registryAccounts;
	return {
		...settings,
		environments: {
			...settings.environments,
			[environmentId]: {
				...environment,
				registryAccounts: {
					...accounts,
					[workspace.accountScope]: { ...accounts?.[workspace.accountScope], workspaceId: workspace.id }
				}
			}
		}
	};
}

export function loadChatModeSettings(
	settingsPath = resolveChatSettingsPath()
): ChatModeSettingsLoadResult {
	const { settings, warning } = loadChatSettings(settingsPath);
	const activeSettings = settings.environments[settings.selectedEnvironment];
	return {
		settings: {
			requestMode: activeSettings.requestMode,
			responseMode: activeSettings.responseMode
		},
		...(warning ? { warning } : {})
	};
}

export function saveChatModeSettings(
	nextSettings: ChatModeSettings,
	settingsPath = resolveChatSettingsPath()
): string | undefined {
	return updateChatSettings((settings) => {
		const current = settings.environments[settings.selectedEnvironment];
		return {
			...settings,
			environments: {
				...settings.environments,
				[settings.selectedEnvironment]: {
					...current,
					requestMode: nextSettings.requestMode,
					responseMode: nextSettings.responseMode
				}
			}
		};
	}, settingsPath);
}

/** Select an environment and optionally replace its saved development origin. */
export function selectChatEnvironment(
	settings: ChatSettings,
	environmentId: AionEnvironmentId,
	origin?: string
): ChatSettings {
	const current = settings.environments[environmentId];
	const controlPlaneOrigin = origin === undefined
		? current.controlPlaneOrigin
		: normalizeControlPlaneOrigin(environmentId, origin);
	const registry = createDefaultRegistryAgentSource(environmentId, controlPlaneOrigin);
	const changed = getControlPlaneApiBaseUrl(environmentId, current.controlPlaneOrigin) !== registry.url;
	const next: ChatEnvironmentSettings = {
		...current,
		controlPlaneOrigin,
		agentSources: {
			...current.agentSources,
			[registry.sourceKey]: {
				...registry,
				...current.agentSources[registry.sourceKey],
				url: registry.url
			}
		},
		// Scoped records stay available when returning to an origin; discard legacy indexes.
		agents: changed
			? Object.fromEntries(Object.entries(current.agents).filter(([, agent]) =>
				agent.sourceKey !== registry.sourceKey || agent.agentKey.startsWith(`${registry.sourceKey}:workspace-`)
			))
			: current.agents
	};
	if (changed) {
		delete next.selectedAgentId;
		delete next.selectedAgentKey;
	}
	return {
		...settings,
		selectedEnvironment: environmentId,
		environments: { ...settings.environments, [environmentId]: next }
	};
}

export function saveSelectedEnvironment(
	environmentId: AionEnvironmentId,
	settingsPath = resolveChatSettingsPath(),
	controlPlaneOrigin?: string
): string | undefined {
	return updateChatSettings((settings) => selectChatEnvironment(settings, environmentId, controlPlaneOrigin), settingsPath);
}

export function saveSelectedAgent(
	environmentId: AionEnvironmentId,
	selectedAgentId: string | undefined,
	settingsPath = resolveChatSettingsPath()
): string | undefined {
	return updateChatSettings((settings) => {
		const current = settings.environments[environmentId];
		const nextEnvironmentSettings: ChatEnvironmentSettings = {
			...current,
			...(selectedAgentId ? { selectedAgentId } : {})
		};
		if (!selectedAgentId) {
			delete nextEnvironmentSettings.selectedAgentId;
		}

		return {
			...settings,
			environments: {
				...settings.environments,
				[environmentId]: nextEnvironmentSettings
			}
		};
	}, settingsPath);
}
