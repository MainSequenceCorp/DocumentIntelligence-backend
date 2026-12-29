import {
  createStaticSiteIframeClient,
  type StaticSiteIframeClient,
} from "@dev-mainsequence/command-center-sdk/embed";
import {
  applyThemePresetToRoot,
  mainSequenceTheme,
  quartzLightTheme,
  resolveCommandCenterThemeById,
} from "@dev-mainsequence/command-center-sdk/theme";

export const local =
  import.meta.env.DEV && parent === window && location.hostname === "127.0.0.1";
export const root = "/api/document-intelligence/v1/";
export type Row = Record<string, any>;
export interface Page {
  items: Row[];
  next_cursor: string | null;
}
export type Access = import("./contract").components["schemas"]["Capabilities"];
export type PrivateResult =
  import("./contract").components["schemas"]["Result"];
const resourceReleaseUid = import.meta.env.VITE_DOCUMENT_INTELLIGENCE_API_UID;
const hostOrigin = import.meta.env.VITE_COMMAND_CENTER_ORIGIN;
export function connect(
  ready: (api: Client) => void,
  status: (s: string) => void,
) {
  const element = document.documentElement;
  applyThemePresetToRoot(element, { theme: quartzLightTheme });
  if (local) {
    ready(new Client());
    return;
  }
  if (!hostOrigin || !resourceReleaseUid || window === parent) {
    status("Open this site from its configured Main Sequence Command Center.");
    return;
  }
  let api: Client | undefined;
  let lastUser: string | null | undefined;
  const channel = createStaticSiteIframeClient({
    channel: "mainsequence.document-intelligence",
    hostOrigin,
    parentWindow: parent,
    onContext(ctx) {
      document.documentElement.lang = ctx.locale;
      const theme = resolveCommandCenterThemeById(ctx.themeId);
      applyThemePresetToRoot(element, {
        theme:
          theme?.mode === ctx.themeMode
            ? theme
            : ctx.themeMode === "dark"
              ? mainSequenceTheme
              : quartzLightTheme,
      });
      if (!api || lastUser !== ctx.userUid) {
        api?.stop.abort();
        channel.clearFastApiCredentials();
        lastUser = ctx.userUid;
        api = new Client(channel);
        ready(api);
      }
    },
    onFastApiStateChange(s) {
      status(
        ["idle", "ready", "cancelled"].includes(s.status)
          ? ""
          : s.status.replaceAll("-", " "),
      );
    },
    onProtocolError() {
      status("Unable to verify the Command Center connection.");
    },
  });
  const listen = (e: MessageEvent) => channel.handleMessage(e);
  window.addEventListener("message", listen);
  channel.announceReady();
  return () => {
    window.removeEventListener("message", listen);
    api?.stop.abort();
    channel.dispose();
  };
}

export class Client {
  readonly stop = new AbortController();
  readonly id = crypto.randomUUID();
  constructor(private transport?: StaticSiteIframeClient) {}
  async fetch(path: string, init: RequestInit = {}) {
    const options = {
      cache: "no-store" as const,
      signal: this.stop.signal,
      ...init,
    };
    const response = await (this.transport
      ? this.transport.fetchFastApi(
          {
            resourceReleaseUid,
            path: root + path,
            retry: init.method ? false : undefined,
          },
          options,
        )
      : fetch(root + path, options));
    if (!response.ok) {
      const error = await response.json().catch(() => ({}));
      throw Error(
        response.status === 412
          ? "Someone updated this revision. Refresh before editing."
          : (error.code || "Request failed").replaceAll("_", " ") +
              " (" +
              response.status +
              ")",
      );
    }
    return response;
  }
  async get<T = Row>(path: string): Promise<T> {
    return (await this.fetch(path)).json();
  }
  async write(
    path: string,
    data: unknown = {},
    match?: number,
    method = "POST",
    key: string = crypto.randomUUID(),
  ): Promise<Row> {
    const form = data instanceof FormData;
    const response = await this.fetch(path, {
      method,
      headers: {
        "Idempotency-Key": key,
        ...(match ? { "If-Match": String(match) } : {}),
        ...(!form ? { "Content-Type": "application/json" } : {}),
      },
      body: form ? data : JSON.stringify(data),
    });
    return response.json();
  }
}
