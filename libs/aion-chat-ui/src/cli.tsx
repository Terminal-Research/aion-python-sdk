#!/usr/bin/env node

import React from "react";
import { render } from "ink";

import { parseCliArgs, printHelp, printRunHelp, printVersion } from "./args.js";
import { ChatApp } from "./app.js";
import { openUrlInDefaultBrowser } from "./lib/browser.js";
import {
	loadChatSettings,
	loadSkippedUpdateVersion,
	saveSelectedEnvironment,
	saveSkippedUpdateVersion,
	selectLoginWorkspace,
	updateChatSettings
} from "./lib/chatSettings.js";
import { buildWebAppRouteUrl } from "./lib/graphql/authBootstrap.js";
import { resolveWorkspaceLogin } from "./lib/workspaceLogin.js";
import {
	detectPackageUpdate,
	formatInstallCommand,
	getUpdateInstallCommand,
	promptForUpdate,
	runUpdateInstall
} from "./lib/updateCheck.js";
import { runHeadless } from "./lib/headlessRun.js";
import { loginWithWorkOS } from "./lib/workosAuth.js";
import { getControlPlaneApiBaseUrl } from "./lib/environment.js";

import { runSkills } from "./skills/commands.js";
import { runFiles } from "./files.js";
import { chatCannotOpen } from "./lib/terminal.js";
import { setHintPlace, shellCommand } from "./lib/hints.js";
import { RUN_EXIT_FAILURE, RUN_EXIT_USAGE } from "./lib/exitCodes.js";
import { CliUsageError, usageError } from "./lib/usageError.js";
import { browserPageMessage, loginTarget } from "./lib/loginOutput.js";
import { runWorkspaceCommand } from "./workspace.js";

async function runLoginCommand(): Promise<void> {
	const { settings } = loadChatSettings();
	const environmentId = settings.selectedEnvironment;
	const controlPlaneOrigin = settings.environments[environmentId].controlPlaneOrigin;
	process.stdout.write(`Signing in to ${loginTarget(environmentId, controlPlaneOrigin)}...\n`);
	const session = await loginWithWorkOS(environmentId, {
		onDeviceAuthorization: async (prompt) => {
			const url = prompt.verificationUriComplete ?? prompt.verificationUri;
			const opened = await openUrlInDefaultBrowser(url);
			process.stdout.write(`${browserPageMessage("the sign-in page", url, opened)}\n\nCode: ${prompt.userCode}\n`);
		},
		onPending: () => {
			process.stdout.write(".");
		},
		onSlowDown: (intervalSeconds) => {
			process.stdout.write(`\nPolling slowed to every ${intervalSeconds}s.\n`);
		}
	}, { controlPlaneOrigin });
	const { postAuthPath, workspace, message } = await resolveWorkspaceLogin({
		environmentId,
		accessToken: session.accessToken,
		controlPlaneOrigin
	});
	if (postAuthPath) {
		const postAuthUrl = buildWebAppRouteUrl(environmentId, postAuthPath);
		const opened = await openUrlInDefaultBrowser(postAuthUrl);
		process.stdout.write(`\n${browserPageMessage("the Aion app", postAuthUrl, opened)}\n`);
	}
	if (workspace) {
		const warning = updateChatSettings((current) => selectLoginWorkspace(current, environmentId, workspace));
		if (warning) process.stderr.write(`${warning}\n`);
	}
	process.stdout.write(`\n${message}\n`);
}

function runEnvironmentCommand(environmentId: Parameters<typeof saveSelectedEnvironment>[0], origin?: string, announce = true): void {
	const warning = saveSelectedEnvironment(environmentId, undefined, origin);
	if (warning) {
		throw new Error(warning);
	}
	const current = loadChatSettings().settings.environments[environmentId];
	if (announce) process.stdout.write(`Aion environment set to ${environmentId} (${getControlPlaneApiBaseUrl(environmentId, current.controlPlaneOrigin)}).\n`);
}

async function continueAfterUpdateCheck(): Promise<boolean> {
	if (process.env.AION_CHAT_SKIP_UPDATE_CHECK === "1") {
		return true;
	}
	if (!process.stdin.isTTY || !process.stdout.isTTY) {
		return true;
	}

	const update = await detectPackageUpdate({
		skippedVersion: loadSkippedUpdateVersion()
	});
	if (!update) {
		return true;
	}

	const choice = await promptForUpdate({ update });
	if (choice === "skip") {
		return true;
	}
	if (choice === "skip-version") {
		const warning = saveSkippedUpdateVersion(update.latestVersion);
		if (warning) {
			process.stderr.write(`${warning}\n`);
		}
		return true;
	}

	const command = getUpdateInstallCommand(choice, update.packageName);
	process.stdout.write(`\nRunning ${formatInstallCommand(command)}\n`);
	const exitCode = await runUpdateInstall(command);
	process.exitCode = exitCode;
	return false;
}

async function readStdin(): Promise<string> {
	process.stdin.setEncoding("utf8");
	let input = "";
	for await (const chunk of process.stdin) {
		input += String(chunk);
	}
	return input;
}

async function runHeadlessCommand(
	options: Parameters<typeof runHeadless>[0]
): Promise<void> {
	const shouldReadStdin =
		options.readMessageFromStdin ||
		(!options.message && !process.stdin.isTTY);
	const message = shouldReadStdin ? await readStdin() : options.message;
	if (!message?.trim()) {
		throw usageError(
			"Missing message for run command",
			shellCommand("aio run --help", "aion chat run --help")
		);
	}

	process.exitCode = await runHeadless({
		...options,
		message
	});
}

/**
 * Runs the command line and sets the exit code.
 *
 * An error ends the process with its message on stderr and nothing more on stdout: a
 * `CliUsageError`, a wrong command line in any command, exits with `RUN_EXIT_USAGE`,
 * and every other error with `RUN_EXIT_FAILURE`.
 */
async function main(): Promise<void> {
	try {
		const command = parseCliArgs(process.argv.slice(2));
		if (command.kind === "files") {
			console.log(await runFiles(command.args));
			return;
		}
		if (command.kind === "skills") {
			await runSkills(command.args);
			return;
		}
		if (command.kind === "help") {
			if (command.command === "run") printRunHelp();
			else printHelp();
			return;
		}
		if (command.kind === "version") {
			printVersion();
			return;
		}
		if (command.kind === "login") {
			await runLoginCommand();
			return;
		}
		if (command.kind === "workspace") {
			process.stdout.write(`${await runWorkspaceCommand(command.selector)}\n`);
			return;
		}
		if (command.kind === "environment") {
			runEnvironmentCommand(command.environmentId, command.controlPlaneOrigin);
			return;
		}
		if (command.options.environmentId) {
			runEnvironmentCommand(command.options.environmentId, command.options.controlPlaneOrigin, false);
		}
		if (command.kind === "run") {
			await runHeadlessCommand(command.options);
			return;
		}

		const cannotOpen = chatCannotOpen(process.stdin);
		if (cannotOpen) {
			throw new Error(cannotOpen);
		}
		if (!(await continueAfterUpdateCheck())) {
			return;
		}

		setHintPlace("chat");
		render(<ChatApp options={command.options} />, {
			exitOnCtrlC: false
		});
	} catch (error) {
		process.stderr.write(
			`${error instanceof Error ? error.message : String(error)}\n\n`
		);
		process.exit(error instanceof CliUsageError ? RUN_EXIT_USAGE : RUN_EXIT_FAILURE);
	}
}

void main();
