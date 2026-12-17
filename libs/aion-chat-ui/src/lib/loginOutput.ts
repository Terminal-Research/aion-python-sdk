import { getWebAppBaseUrl, type AionEnvironmentId } from "./environment.js";
import { formatHint } from "./hints.js";

/**
 * Where a login goes, as an address the reader recognises: the custom API
 * origin when one is set for development, else the environment's web app.
 */
export function loginTarget(environmentId: AionEnvironmentId, controlPlaneOrigin?: string): string {
	return controlPlaneOrigin ?? getWebAppBaseUrl(environmentId);
}

/**
 * The lines that send the reader to a page in the browser.
 *
 * The link is always printed: a started browser command does not mean the page
 * appeared, as over SSH, in WSL or behind another window.
 */
export function browserPageMessage(page: string, url: string, opened: boolean): string {
	return opened
		? formatHint(`Opening ${page} in your browser. If it did not open, go to`, [url])
		: formatHint(`Open ${page} in your browser`, [url]);
}
