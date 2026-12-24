import {
  app, BrowserWindow, dialog, ipcMain, Menu, nativeImage, powerMonitor, protocol, session, shell, systemPreferences, Tray,
  type IpcMainInvokeEvent, type MenuItem, type MenuItemConstructorOptions, type Session,
} from "electron";
import { randomUUID } from "node:crypto";
import { existsSync, readFileSync } from "node:fs";
import { join } from "node:path";
import {
  APP_ID, BRIDGE_VERSION, IPC, isAttachmentId, isAuthState, isBadgeCount, isIdentifier, isLoginRequest, isNotificationDismissal, isNotificationKey, isNotificationRequest, isRecord,
  type DesktopAuthState, type DesktopCapabilities, type DesktopEvent, type Platform, type WindowState,
} from "./contract";
import { resolveConfiguration, type RuntimeConfiguration } from "./config";
import { configureProxy, selectServer } from "./server-selection";
import { readServerSelection, writeServerSelection } from "./server-store";
import { defaultProxySettings, proxyRoutes, readProxySettings, writeProxySettings } from "./proxy-settings";
import { createElectronNotificationPort } from "./electron-notifications";
import { coordinateNotificationPermissionController, createNotificationPermissionController, type NotificationPermissionController } from "./notification-permission";
import { FileMetadataStore } from "./notification-store";
import { NotificationService } from "./notifications";
import { createHiddenRecoveryScheduler, isAbortedNavigation } from "./lifecycle";
import { createMediaPermissionPolicy } from "./media-permissions";
import { AuthFailure, DesktopAuthService } from "./desktop-auth";
import { createElectronAuthAttempt, installAuthCookieBarrier } from "./electron-auth";
import { confirmExternalLink } from "./external-link-dialog";
import { UpdateService, UPDATE_INTERVAL } from "./updates";
import { createElectronUpdatePort } from "./electron-updates";
import { renderBadgeBitmap } from "./taskbar-badge";
import { createLinuxAutostart } from "./linux-desktop-entry";
import { createLinuxDesktopIntegration } from "./linux-desktop-integration";
import { UPDATE_IPC } from "./update-ipc";
import {
  ATTACHMENT_PATH, ERROR_URL, SPIKE_ORIGIN, TRUSTED_ORIGIN_ARGUMENT, externalHTTPSURL, isAllowedFrameNavigation, isAttachmentDocumentURL, isTrustedSender, isTrustedURL,
  loginNavigationDoor, spikeResource,
} from "./security";

app.setName("Chat Desktop Spike");
app.setPath("userData", join(app.getPath("appData"), "Chat Desktop Spike"));
app.setAppUserModelId(APP_ID);
if (process.platform === "linux") app.setDesktopName(`${APP_ID}.desktop`);
app.enableSandbox();

// Resolve the explicit diagnostic-build marker before Chromium registers custom schemes.
// OS cold activation does not preserve a manually supplied --spike launch argument.
let runtimeConfiguration = (() => {
  try { return configuration(); } catch { return null; }
})();
protocol.registerSchemesAsPrivileged([
  { scheme: "chat-desktop-error", privileges: { standard: true, secure: true } },
  ...(runtimeConfiguration?.spike ? [{ scheme: "chat-spike", privileges: { standard: true, secure: true, supportFetchAPI: true } }] : []),
]);

let mainWindow: BrowserWindow | null = null;
let latestBadgeCount = 0;
let mediaNavigationGeneration = 0;
let tray: Tray | null = null;
let notifications: NotificationService | null = null;
let desktopAuth: DesktopAuthService | null = null;
let nativeUpdates: UpdateService | null = null;
let updateTimer: ReturnType<typeof setInterval> | null = null;
let compatibilityLogin = false;
let compatibilityDialog: AbortController | null = null;
let quitting = false;
let rendererReady = false;
let notificationAccount: string | null = null;
let notificationAccountGeneration = 0;
let pendingFocus = false;
let restoreMissingWindow: (() => void) | null = null;
let externalPrompt: AbortController | null = null;
let serverPrompt: AbortController | null = null;
let proxyPrompt: AbortController | null = null;
let reloadPrompt: Promise<void> | null = null;
let reloadClient: (() => Promise<void>) | null = null;
let integrateLinuxDesktop: ((manual?: boolean) => Promise<void>) | null = null;

function serverSelectionPath(): string {
  return join(app.getPath("userData"), "server-selection.json");
}

function proxySettingsPath(): string {
  return join(app.getPath("userData"), "proxy-settings.json");
}

async function changeProxy(): Promise<void> {
  if (quitting || proxyPrompt || serverPrompt) return;
  const controller = new AbortController();
  proxyPrompt = controller;
  try {
    focusWindow();
    const parent = mainWindow && !mainWindow.isDestroyed() ? mainWindow : undefined;
    let current = defaultProxySettings;
    let needsReset = false;
    try { current = readProxySettings(proxySettingsPath()); }
    catch { needsReset = true; }
    const saved = await configureProxy({ parent, signal: controller.signal, current, needsReset,
      save: (value) => { writeProxySettings(proxySettingsPath(), value); } });
    if (!saved || quitting || controller.signal.aborted) return;
    try { app.relaunch(); }
    catch { console.error("Desktop proxy settings saved; automatic restart unavailable"); }
    finally {
      // A saved proxy must never leave this process running on the previous route.
      app.quit();
    }
  } catch {
    diagnostic = "Не удалось открыть настройки прокси или перезапустить приложение";
    if (!quitting) dialog.showErrorBox("Настройки прокси", diagnostic);
  } finally { if (proxyPrompt === controller) proxyPrompt = null; }
}

async function changeServer(config: RuntimeConfiguration): Promise<void> {
  if (quitting || proxyPrompt || serverPrompt || config.spike || process.env.DESKTOP_APP_URL !== undefined) return;
  focusWindow();
  const parent = mainWindow;
  if (!parent || parent.isDestroyed()) return;
  const controller = new AbortController();
  serverPrompt = controller;
  try {
    const selected = await selectServer({ initialURL: config.appURL, parent, signal: controller.signal, switching: true });
    if (!selected || quitting || controller.signal.aborted || parent !== mainWindow || parent.isDestroyed()) return;
    const next = configuration(selected);
    if (next.trustedOrigin === config.trustedOrigin) return;
    writeServerSelection(serverSelectionPath(), next.appURL);
    app.relaunch();
    // An explicit host switch is a full process boundary, never a mutation of a live trust policy.
    quitting = true;
    externalPrompt?.abort(); compatibilityDialog?.abort(); desktopAuth?.dispose();
    app.quit();
  } catch {
    diagnostic = "Не удалось сохранить сервер или перезапустить приложение";
    if (!quitting) dialog.showErrorBox("Смена сервера", "Не удалось сменить сервер. Проверьте доступ к локальным настройкам и повторите попытку.");
  } finally {
    if (serverPrompt === controller) serverPrompt = null;
  }
}
let diagnostic = "Запуск прототипа";
type StartupStage = "configuration" | "waiting-app-ready" | "app-ready" | "selecting-server" | "creating-session"
  | "installing-session-policy" | "session-policy-installed" | "creating-notification-service"
  | "starting-notification-history" | "notification-history-requested" | "registering-ipc"
  | "creating-window" | "window-created" | "installing-window-policy" | "window-policy-installed"
  | "installing-menus" | "loading-target" | "load-requested" | "window-ready";
let startupStage: StartupStage = "configuration";

function setStartupStage(stage: StartupStage): void {
  startupStage = stage;
  if (runtimeConfiguration?.spike) console.info(`Desktop startup stage: ${stage}`);
}

function focusWindow(): void {
  const window = mainWindow;
  if (quitting) return;
  if (!window || window.isDestroyed()) { pendingFocus = true; restoreMissingWindow?.(); return; }
  if (window.isMinimized()) window.restore();
  window.show();
  window.focus();
  pendingFocus = false;
}

function windowState(): WindowState {
  const window = mainWindow;
  if (!window || window.isDestroyed()) return { focused: false, visible: false, minimized: false };
  return { focused: window.isFocused(), visible: window.isVisible(), minimized: window.isMinimized() };
}

function platform(): Platform {
  if (process.platform === "darwin" || process.platform === "win32" || process.platform === "linux") return process.platform;
  throw new Error("Unsupported desktop platform");
}

function configuration(selectedURL?: string): RuntimeConfiguration {
  let build: unknown = { appUrl: null };
  const path = join(__dirname, "desktop-config.json");
  if (existsSync(path)) build = JSON.parse(readFileSync(path, "utf8"));
  return resolveConfiguration(process.argv, process.env.DESKTOP_APP_URL ?? selectedURL, build);
}

function trayIcon(): Electron.NativeImage {
  return nativeImage.createFromPath(join(__dirname, "app-icon.png")).resize({ width: 20, height: 20 });
}

function applyBadge(count: number): void {
  latestBadgeCount = count;
  if (quitting) return;
  if (process.platform === "win32") {
    const window = mainWindow;
    if (!window || window.isDestroyed()) return;
    try {
      const bitmap = renderBadgeBitmap(count);
      const icon = bitmap ? nativeImage.createFromBitmap(bitmap.pixels, {
        width: bitmap.width, height: bitmap.height, scaleFactor: 1,
      }) : null;
      window.setOverlayIcon(icon, count === 0 ? "" : `Непрочитанных: ${count}`);
    } catch { diagnostic = "Badge недоступен в текущем окружении ОС"; }
  } else {
    try { if (!app.setBadgeCount(count)) diagnostic = "Badge недоступен в текущем окружении ОС"; }
    catch { diagnostic = "Badge недоступен в текущем окружении ОС"; }
  }
}

function emit(config: RuntimeConfiguration, event: DesktopEvent): void {
  const window = mainWindow;
  if ((!rendererReady && event.type !== "auth-state") || !window || window.isDestroyed() || window.webContents.isDestroyed()) return;
  const frame = window.webContents.mainFrame;
  if (!isTrustedSender({ expectedContents: true, mainFrame: true, frameOrigin: frame.origin, frameURL: frame.url }, config.trustedOrigin)) return;
  frame.send(IPC.event, event);
}

function authorize(event: IpcMainInvokeEvent, config: RuntimeConfiguration): void {
  const window = mainWindow;
  const frame = event.senderFrame;
  if (quitting || !window || window.isDestroyed() || window.webContents.isDestroyed() || !frame || frame.isDestroyed() || !isTrustedSender({
    expectedContents: event.sender === window.webContents,
    mainFrame: frame === window.webContents.mainFrame && frame.parent === null,
    frameOrigin: frame.origin, frameURL: frame.url,
  }, config.trustedOrigin)) throw new Error("Desktop IPC sender rejected");
}

function registerIPC(
  config: RuntimeConfiguration, service: NotificationService, badge: boolean, permission: NotificationPermissionController, updates: UpdateService,
): void {
  const documentGuard = (event: IpcMainInvokeEvent, account: boolean): (() => boolean) => {
    const window = mainWindow;
    const frame = event.senderFrame;
    const navigation = mediaNavigationGeneration;
    const binding = notificationAccountGeneration;
    const url = frame?.url;
    return () => {
      if (quitting || window !== mainWindow || frame !== mainWindow?.webContents.mainFrame
        || frame?.url !== url || mainWindow?.webContents.getURL() !== url
        || navigation !== mediaNavigationGeneration || binding !== notificationAccountGeneration
        || (account && (!rendererReady || notificationAccount === null))) return false;
      try { authorize(event, config); return true; } catch { return false; }
    };
  };
  const foreground = () => {
    const state = windowState();
    return state.focused && state.visible && !state.minimized;
  };
  const restoreIfGranted = () => {
    if (permission.current() === "granted") void service.restoreNative();
  };
  const handle = (channel: string, count: number, action: (args: unknown[], event: IpcMainInvokeEvent) => unknown) => {
    ipcMain.handle(channel, (event: IpcMainInvokeEvent, ...args: unknown[]) => {
      authorize(event, config);
      if (args.length !== count) throw new Error("Invalid desktop IPC arguments");
      try {
        const result = action(args, event);
        if (result instanceof Promise) return result.catch(() => { throw new Error("Desktop operation failed"); });
        return result;
      } catch { throw new Error("Desktop operation failed"); }
    });
  };
  handle(IPC.reloadClient, 0, (_args, event) => {
    const current = documentGuard(event, false);
    if (!current() || !reloadClient) throw new Error("Reload context unavailable");
    return reloadClient();
  });
  handle(IPC.openPdfInBrowser, 1, async ([attachmentId], event) => {
    const current = documentGuard(event, true);
    if (config.spike || !isAttachmentId(attachmentId) || !current() || !foreground() || event.sender.isLoadingMainFrame()) {
      throw new Error("PDF browser context unavailable");
    }
    // The browser authorizes the attachment with its own session. Never send Electron credentials.
    const url = new URL(`${ATTACHMENT_PATH}${attachmentId}`, config.trustedOrigin);
    try { await shell.openExternal(url.href); return true; } catch { return false; }
  });
  handle(UPDATE_IPC.getState, 0, () => updates.getState());
  for (const action of ["check", "download", "install", "openRelease"] satisfies Array<keyof typeof UPDATE_IPC>) {
    handle(UPDATE_IPC[action], 0, (_args, event) => {
      const current = documentGuard(event, false);
      if (!current() || !foreground()) throw new Error("Update context unavailable");
      if (action === "install" || action === "openRelease") return updates[action]({ current, foreground });
      return updates[action]();
    });
  }
  handle(IPC.capabilities, 0, (): DesktopCapabilities => ({
    version: BRIDGE_VERSION, platform: platform(), notifications: service.supported(),
    notificationPermission: "unknown", badge, lifecycle: true, productionAuth: !config.spike,
  }));
  handle(IPC.getNotificationPermission, 0, async (_args, event) => {
    const current = documentGuard(event, false);
    const result = await permission.get(current);
    if (!current()) return "unknown";
    restoreIfGranted();
    return result;
  });
  handle(IPC.requestNotificationPermission, 0, async (_args, event) => {
    const current = documentGuard(event, true);
    if (!current() || !foreground()) throw new Error("Notification consent context unavailable");
    const result = await permission.request(current, () => current() && foreground());
    if (!current()) return "unknown";
    restoreIfGranted();
    return result;
  });
  handle(IPC.openNotificationSettings, 0, async (_args, event) => {
    const current = documentGuard(event, true);
    if (!current() || !foreground()) throw new Error("Notification settings context unavailable");
    const status = await permission.get(current);
    if (process.platform !== "darwin" || status !== "denied" || !current() || !foreground()) return;
    // macOS has no public notification-settings URL API: fixed best-effort pane, never renderer input.
    await shell.openExternal(`x-apple.systempreferences:com.apple.Notifications-Settings.extension?id=${APP_ID}`);
  });
  handle(IPC.getAuthState, 0, () => desktopAuth?.getState() ?? { status: "error", code: "unavailable" });
  handle(IPC.beginLogin, 1, ([request]) => {
    if (!isLoginRequest(request)) throw new Error("Invalid desktop login request");
    compatibilityLogin = false;
    compatibilityDialog?.abort();
    return desktopAuth?.begin(request) ?? { status: "error", code: "unavailable" };
  });
  handle(IPC.cancelLogin, 0, () => { desktopAuth?.cancel(); });
  handle(IPC.setAccount, 1, ([accountId]) => {
    if (accountId !== null && !isIdentifier(accountId)) throw new Error("Invalid account identifier");
    // An already-ready renderer may receive pending activation during account binding.
    emit(config, { type: "window-state", state: windowState() });
    notificationAccountGeneration++;
    externalPrompt?.abort();
    notificationAccount = accountId;
    service.setAccount(accountId);
    if (badge) applyBadge(0);
  });
  handle(IPC.showNotification, 1, async ([request], event) => {
    if (!isNotificationRequest(request)) throw new Error("Invalid notification");
    if (process.platform === "darwin") {
      const context = documentGuard(event, false);
      const current = () => context() && notificationAccount !== null;
      const status = await permission.get(current);
      if (!current() || status !== "granted") return { accepted: false, reason: "failed" };
      restoreIfGranted();
    }
    return service.show(request);
  });
  handle(IPC.closeNotification, 1, ([key]) => {
    if (!isNotificationKey(key)) throw new Error("Invalid notification key");
    service.close(key);
  });
  handle(IPC.clearNotifications, 0, () => { service.clear(); });
  handle(IPC.dismissNotifications, 1, ([selector]) => {
    if (!isNotificationDismissal(selector)) throw new Error("Invalid notification dismissal");
    service.dismiss(selector);
  });
  handle(IPC.setBadge, 1, ([count]) => {
    if (!isBadgeCount(count)) throw new Error("Invalid badge count");
    if (badge) applyBadge(count);
  });
  handle(IPC.ready, 0, () => {
    rendererReady = true;
    emit(config, { type: "window-state", state: windowState() });
    service.setReady(true);
  });
}

async function openExternal(
  config: RuntimeConfiguration, window: BrowserWindow, value: string, current: () => boolean,
): Promise<void> {
  const url = externalHTTPSURL(value, config.trustedOrigin);
  if (!url || externalPrompt || !current()) return;
  const controller = new AbortController();
  externalPrompt = controller;
  try {
    const confirmed = await confirmExternalLink({ parent: window, url, signal: controller.signal });
    if (confirmed && !controller.signal.aborted && current()) await shell.openExternal(url);
  } catch { diagnostic = "Не удалось открыть внешнюю ссылку"; }
  finally { if (externalPrompt === controller) externalPrompt = null; }
}

function installSessionPolicy(ses: Session, config: RuntimeConfiguration): void {
  // Only the live trusted macOS main document may request microphone/camera access on use.
  // Browser notifications, screen and device permissions remain denied.
  const media = createMediaPermissionPolicy({
    platform: process.platform, spike: config.spike, trustedOrigin: config.trustedOrigin,
    owner: () => quitting ? null : mainWindow, generation: () => mediaNavigationGeneration,
    system: systemPreferences, diagnose: (message) => { diagnostic = message; },
  });
  const clipboardOriginAgrees = (value: unknown) => value === config.trustedOrigin || value === `${config.trustedOrigin}/`;
  const clipboardAllowed = (contents: unknown, details: unknown): boolean => {
    try {
      if (quitting || config.spike || !config.trustedOrigin.startsWith("https://")
          || !isRecord(details) || details.isMainFrame !== true) return false;
      const window = mainWindow;
      if (!window || window.isDestroyed() || contents !== window.webContents || window.webContents.isDestroyed()) return false;
      const frame = window.webContents.mainFrame;
      if (frame.isDestroyed() || frame.parent !== null || frame.origin !== config.trustedOrigin
          || !isTrustedURL(frame.url, config.trustedOrigin) || window.webContents.getURL() !== frame.url
          || details.requestingUrl !== frame.url) return false;
      return (details.securityOrigin === undefined || clipboardOriginAgrees(details.securityOrigin))
        && (details.requestingOrigin === undefined || clipboardOriginAgrees(details.requestingOrigin))
        && (details.embeddingOrigin === undefined || clipboardOriginAgrees(details.embeddingOrigin));
    } catch { return false; }
  };
  ses.setPermissionRequestHandler((contents, permission, callback, details) => {
    if (permission === "clipboard-sanitized-write") { callback(clipboardAllowed(contents, details)); return; }
    media.request(contents, permission, callback, details);
  });
  ses.setPermissionCheckHandler((contents, permission, requestingOrigin, details) => {
    if (permission === "clipboard-sanitized-write") return clipboardOriginAgrees(requestingOrigin) && clipboardAllowed(contents, details);
    return media.check(contents, permission, requestingOrigin, details);
  });
  ses.setDevicePermissionHandler(() => false);
  ses.setDisplayMediaRequestHandler((_request, callback) => callback({}));
  ses.on("file-system-access-restricted", (_event, _details, callback) => callback("deny"));
  ses.on("will-download", (event, item, contents, frame) => {
    const window = mainWindow;
    if (!window || window.isDestroyed() || contents !== window.webContents || !frame
        || frame !== contents.mainFrame || frame.origin !== config.trustedOrigin
        || item.getInitiatorOrigin() !== config.trustedOrigin
        || !isTrustedURL(frame.url, config.trustedOrigin)
        || !isTrustedURL(item.getURL(), config.trustedOrigin)
        || item.getURLChain().length === 0
        || !item.getURLChain().every((url) => isTrustedURL(url, config.trustedOrigin))) {
      event.preventDefault();
      diagnostic = "Загрузка заблокирована политикой D1; Blob/P2P и внешние файлы требуют D5";
      return;
    }
    // Keep the authenticated Electron session and its native save dialog; never shell.openExternal a file URL.
    item.setSaveDialogOptions({ title: "Сохранить файл из Chat" });
    item.once("done", (_downloadEvent, state) => {
      diagnostic = state === "completed" ? "Файл сохранён" : "Загрузка отменена или прервана";
    });
  });
  ses.protocol.handle("chat-desktop-error", (request) => {
    if (request.url !== ERROR_URL || request.method !== "GET") return new Response(null, { status: 404 });
    if (config.spike) console.info("Desktop recovery page: served");
    return new Response("<!doctype html><html lang=\"ru\"><meta charset=\"utf-8\"><title>Chat Desktop Spike</title><h1>Chat Desktop Spike: страница недоступна</h1><p>Страница закрыта или недоступна. Получение событий этой страницей приостановлено. Проверьте сеть и HTTPS-адрес сервера. В меню приложения доступны «Настройки прокси…», «Перезагрузить клиент…» и диагностика.</p><p>Вход выполняется только в системном браузере с кодом и явным подтверждением. Переходы к IdP внутри приложения запрещены.</p></html>", {
      headers: { "Content-Type": "text/html; charset=utf-8", "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'; base-uri 'none'" },
    });
  });
  if (config.spike) {
    ses.protocol.handle("chat-spike", async (request) => {
      const resource = spikeResource(request.url);
      if (!resource || request.method !== "GET"
          || ("initiatorOrigin" in request && request.initiatorOrigin !== undefined && request.initiatorOrigin !== SPIKE_ORIGIN)) {
        return new Response(null, { status: 404 });
      }
      try {
        const body = readFileSync(join(__dirname, "spike", resource.file), "utf8");
        return new Response(body, { headers: {
          "Content-Type": resource.contentType, "Cache-Control": "no-store",
          "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; frame-src 'self'; frame-ancestors 'self'; base-uri 'none'; form-action 'none'",
          "X-Content-Type-Options": "nosniff",
        } });
      } catch { return new Response(null, { status: 500 }); }
    });
  }
}

function handleAuthState(config: RuntimeConfiguration, state: DesktopAuthState): void {
  if (!isAuthState(state)) return;
  emit(config, { type: "auth-state", state });
  if (!compatibilityLogin) return;
  const window = mainWindow;
  if (state.status !== "waiting") {
    compatibilityDialog?.abort();
    compatibilityDialog = null;
  }
  if (state.status === "waiting" && !compatibilityDialog && window && !window.isDestroyed()) {
    const controller = new AbortController();
    compatibilityDialog = controller;
    // A parent window is required for cancellable asynchronous message boxes on macOS.
    void dialog.showMessageBox(window, {
      type: "info", title: "Вход в Chat через системный браузер", message: `Код подтверждения: ${state.userCode}`,
      detail: "Введите этот код на странице Chat в системном браузере, затем проверьте аккаунт и явно подтвердите вход. Код действует не более пяти минут. Не передавайте его другим людям.",
      buttons: ["Отменить вход"], defaultId: 0, cancelId: 0, noLink: true, signal: controller.signal,
    }).then(() => {
      if (!controller.signal.aborted && compatibilityDialog === controller) desktopAuth?.cancel();
    }).catch(() => {
      if (!controller.signal.aborted && compatibilityDialog === controller) desktopAuth?.cancel();
    });
  } else if (state.status === "error" || state.status === "denied" || state.status === "expired") {
    compatibilityLogin = false;
    diagnostic = state.status === "error" ? `Вход не выполнен: ${state.code}` : `Вход не выполнен: ${state.status}`;
    if (window && !window.isDestroyed()) void dialog.showMessageBox(window, {
      type: "warning", title: "Вход в Chat", message: diagnostic,
      detail: "Встроенный OAuth не используется. Проверьте доступность обновлённого сервера и повторите вход.",
      buttons: ["Закрыть"], noLink: true,
    }).catch(() => {});
  } else if (state.status === "success" || state.status === "cancelled") compatibilityLogin = false;
}

function interceptLoginNavigation(
  window: BrowserWindow, config: RuntimeConfiguration, url: string, isMainFrame: boolean,
): boolean {
  const door = loginNavigationDoor(url, config.trustedOrigin, isMainFrame);
  if (door === null || !desktopAuth || window !== mainWindow || quitting) return false;
  compatibilityLogin = true;
  handleAuthState(config, desktopAuth.begin({ door }));
  return true;
}

function installWindowPolicy(
  window: BrowserWindow, config: RuntimeConfiguration, service: NotificationService, recoverRoot: () => void,
): void {
  const contents = window.webContents;
  contents.on("will-attach-webview", (event) => event.preventDefault());
  contents.on("content-bounds-updated", (event) => event.preventDefault());
  contents.on("will-frame-navigate", (details) => {
    if ((details.isMainFrame && isAttachmentDocumentURL(details.url, config.trustedOrigin)) ||
        interceptLoginNavigation(window, config, details.url, details.isMainFrame)) {
      details.preventDefault();
      return;
    }
    if (!isAllowedFrameNavigation(details.url, config.trustedOrigin, details.isMainFrame)) {
      details.preventDefault();
      diagnostic = "Переход на чужой origin запрещён. Для входа используйте системный браузер";
    }
  });
  contents.on("will-redirect", (details) => {
    if ((details.isMainFrame && isAttachmentDocumentURL(details.url, config.trustedOrigin)) ||
        interceptLoginNavigation(window, config, details.url, details.isMainFrame)) {
      details.preventDefault();
      return;
    }
    if (!isAllowedFrameNavigation(details.url, config.trustedOrigin, details.isMainFrame)) {
      details.preventDefault();
      diagnostic = "Внешний redirect заблокирован; вход возможен только через системный браузер";
      if (details.isMainFrame) {
        let destinationOrigin = "invalid";
        try { destinationOrigin = new URL(details.url).origin; } catch { /* Never log raw navigation input. */ }
        console.error(`Desktop navigation blocked: external redirect origin=${destinationOrigin}`);
        void showErrorPage(window);
      }
    }
  });
  contents.setWindowOpenHandler((details) => {
    if (details.postBody || isAttachmentDocumentURL(details.url, config.trustedOrigin)) return { action: "deny" };
    if (contents.mainFrame.origin === config.trustedOrigin && interceptLoginNavigation(window, config, details.url, true)) return { action: "deny" };
    if (isTrustedURL(details.url, config.trustedOrigin)) {
      setImmediate(() => { if (!window.isDestroyed()) void window.loadURL(details.url).catch((error: unknown) => {
        if (!isAbortedNavigation(error)) return showErrorPage(window);
      }); });
    } else {
      const frame = contents.mainFrame;
      const documentURL = frame.url;
      const navigation = mediaNavigationGeneration;
      const account = notificationAccountGeneration;
      // Neither the scheduled prompt nor its answer may outlive the requesting document/account.
      const current = () => !quitting && mainWindow === window && !window.isDestroyed()
        && !contents.isDestroyed() && !frame.isDestroyed() && frame === contents.mainFrame
        && window.isVisible() && !window.isMinimized() && contents.getURL() === documentURL
        && frame.url === documentURL && navigation === mediaNavigationGeneration
        && account === notificationAccountGeneration && isTrustedSender({
          expectedContents: true, mainFrame: frame.parent === null, frameOrigin: frame.origin, frameURL: frame.url,
        }, config.trustedOrigin);
      setImmediate(() => { void openExternal(config, window, details.url, current); });
    }
    return { action: "deny" };
  });
  contents.on("did-start-navigation", (details) => {
    // A consent answer must not revive a request from an earlier document, even after back/reload.
    if (details.isMainFrame) { mediaNavigationGeneration++; externalPrompt?.abort(); }
    if (details.isMainFrame && !details.isSameDocument) {
      rendererReady = false;
      service.setReady(false);
    }
  });
  // Also invalidate requests made by the departing document while navigation was in flight.
  contents.on("did-navigate", () => { mediaNavigationGeneration++; externalPrompt?.abort(); });
  contents.on("did-fail-load", (_event, code, _description, _url, isMainFrame) => {
    if (!isMainFrame || code === -3) return;
    diagnostic = `Не удалось загрузить страницу (код ${code})`;
    console.error(`Desktop main-frame load failed code=${code}`);
    void showErrorPage(window);
  });
  contents.on("render-process-gone", () => {
    externalPrompt?.abort();
    mediaNavigationGeneration++;
    rendererReady = false;
    service.setReady(false);
    diagnostic = "Renderer завершился; используйте «Перезагрузить клиент…»";
    void showErrorPage(window);
  });
  contents.on("unresponsive", () => { diagnostic = "Renderer не отвечает; получение событий не гарантируется"; });
  contents.on("will-prevent-unload", (event) => { if (quitting) event.preventDefault(); });
  const emitState = () => emit(config, { type: "window-state", state: windowState() });
  window.on("focus", emitState);
  window.on("blur", emitState);
  window.on("show", emitState);
  window.on("hide", () => { externalPrompt?.abort(); emitState(); });
  window.on("minimize", () => { externalPrompt?.abort(); emitState(); });
  window.on("restore", emitState);
  window.on("close", (event) => {
    externalPrompt?.abort();
    if (quitting) return;
    event.preventDefault();
    if (tray || process.platform === "darwin") window.hide();
    else {
      diagnostic = "Tray недоступен: крестик сворачивает окно, чтобы не потерять доступ к приложению";
      window.minimize();
    }
  });
  window.on("closed", () => {
    if (mainWindow !== window) return;
    externalPrompt?.abort();
    mainWindow = null;
    rendererReady = false;
    service.setReady(false);
    recoverRoot();
  });
}

async function showErrorPage(window: BrowserWindow): Promise<void> {
  if (window.isDestroyed()) {
    if (runtimeConfiguration?.spike) console.info("Desktop recovery page: skipped-destroyed");
    return;
  }
  if (window.webContents.getURL() === ERROR_URL) {
    if (runtimeConfiguration?.spike) console.info("Desktop recovery page: skipped-current");
    return;
  }
  if (runtimeConfiguration?.spike) console.info("Desktop recovery page: requested");
  try {
    await window.loadURL(ERROR_URL);
    if (runtimeConfiguration?.spike) console.info("Desktop recovery page: loaded");
  } catch (error) {
    if (isAbortedNavigation(error)) return;
    const code = typeof error === "object" && error !== null && "errno" in error
      && typeof error.errno === "number" && Number.isSafeInteger(error.errno)
      && error.errno >= -100_000 && error.errno <= 0 ? error.errno : "unknown";
    if (runtimeConfiguration?.spike) console.info(`Desktop recovery page: failed code=${code}`);
    diagnostic = "Не удалось показать локальную диагностику; используйте меню приложения";
  }
}

type AutostartState = "disabled" | "enabled" | "requires-approval";
function desktopAutostart(config: RuntimeConfiguration): { read(): AutostartState; write(enabled: boolean): void } | null {
  if (!app.isPackaged || config.spike) return null;
  if (process.platform === "darwin") return {
    read: () => {
      const state = app.getLoginItemSettings();
      return state.status === "requires-approval" ? "requires-approval" : state.openAtLogin ? "enabled" : "disabled";
    },
    write: (openAtLogin) => app.setLoginItemSettings({ openAtLogin }),
  };
  if (process.platform === "win32") return {
    read: () => app.getLoginItemSettings().launchItems.some((item) =>
      item.scope === "user" && item.name === APP_ID && item.enabled && item.args.length === 0) ? "enabled" : "disabled",
    write: (openAtLogin) => app.setLoginItemSettings({ openAtLogin, enabled: openAtLogin, name: APP_ID }),
  };
  if (process.platform !== "linux" || !process.env.APPIMAGE) return null;
  const linux = createLinuxAutostart({ appImage: process.env.APPIMAGE, xdgConfigHome: process.env.XDG_CONFIG_HOME, homeDirectory: app.getPath("home") });
  return { read: () => linux.read() ? "enabled" : "disabled", write: linux.write };
}

function installMenus(config: RuntimeConfiguration, service: NotificationService, reload: () => Promise<void>): void {
  const autostart = desktopAutostart(config);
  const autostartId = "desktop-autostart";
  let trayMenu: Menu | undefined;
  let appMenu: Menu;
  const readAutostart = () => {
    try { return autostart?.read(); } catch { return undefined; }
  };
  const syncAutostart = (state: AutostartState | undefined) => {
    const checked = state !== undefined && state !== "disabled";
    const appItem = appMenu.getMenuItemById(autostartId);
    const trayItem = trayMenu?.getMenuItemById(autostartId);
    if (appItem) appItem.checked = checked;
    if (trayItem && trayMenu) {
      trayItem.checked = checked;
      // Linux tray providers require reapplying the menu after editing an item.
      if (process.platform === "linux") tray?.setContextMenu(trayMenu);
    }
  };
  const changeAutostart = (item: MenuItem) => {
    if (!autostart || quitting) { syncAutostart(readAutostart()); return; }
    const wanted = item.checked;
    try {
      autostart.write(wanted);
      const state = autostart.read();
      if ((state !== "disabled") !== wanted) throw new Error("OS did not apply autostart");
      if (state === "requires-approval") {
        dialog.showErrorBox("Автозапуск", "Разрешите запуск Chat в системных настройках macOS: «Основные → Объекты входа и расширения».");
      }
    } catch {
      dialog.showErrorBox("Автозапуск", "Не удалось изменить автозапуск. Проверьте настройки запуска приложений в системе и повторите попытку.");
    } finally {
      syncAutostart(readAutostart());
    }
  };
  const autostartState = readAutostart();
  const diagnostics = async () => {
    const state = windowState();
    await dialog.showMessageBox({
      type: "info", title: "Chat Desktop Spike — диагностика", message: diagnostic,
      detail: `Режим: ${config.spike ? "локальный --spike" : "HTTPS оболочка"}\nФокус: ${state.focused}; видно: ${state.visible}; свёрнуто: ${state.minimized}\nNative notifications API: ${service.supported()} (не гарантия показа ОС)\n${process.platform === "linux" ? `Badge Linux: LauncherEntry; успешный вызов API не гарантирует видимый счётчик. Нужны поддержка панели и зарегистрированный ${APP_ID}.desktop. Для AppImage используйте меню «Добавить в меню приложений…».\n` : ""}Крестик скрывает окно; «Выход» завершает получение событий.\nСистемный вход: ${config.spike ? "выключен в --spike" : "реализован; сервер и IdP требуют отдельной приёмки"}. Микрофон и камера: только доверенное главное окно macOS с отдельным согласием ОС для каждого устройства; демонстрация экрана запрещена.`,
    });
  };
  const menuOperation = (operation: () => void) => () => {
    try { operation(); }
    catch { diagnostic = "Операция меню не выполнена; проверьте локальное хранилище и повторите попытку"; }
  };
  const actions: MenuItemConstructorOptions[] = [
    { label: "Открыть", click: focusWindow },
    { label: "Скрыть окно", accelerator: "CommandOrControl+W", click: () => mainWindow?.close() },
    { label: "Перезагрузить клиент…", accelerator: "CommandOrControl+Shift+R",
      click: () => { void reload().catch(() => { diagnostic = "Не удалось перезагрузить клиент; повторите действие через меню приложения"; }); } },
    { label: "Сменить сервер…", enabled: !config.spike && process.env.DESKTOP_APP_URL === undefined,
      click: () => { void changeServer(config); } },
    ...(!config.spike ? [{ label: "Настройки прокси…", click: () => { void changeProxy(); } }] : []),
    ...(autostart ? [{ id: autostartId, label: "Запускать при входе в систему", type: "checkbox" as const,
      checked: autostartState !== undefined && autostartState !== "disabled", click: changeAutostart }] : []),
    ...(integrateLinuxDesktop ? [{ label: "Добавить в меню приложений…", click: () => { focusWindow(); void integrateLinuxDesktop?.(true); } }] : []),
    { label: "Диагностика фокуса и ограничений", click: () => { void diagnostics().catch(() => { diagnostic = "Диалог диагностики недоступен"; }); } },
    { label: "Тестовое уведомление (--spike)", enabled: config.spike, click: menuOperation(() => {
      if (!config.spike) return;
      service.setAccount("spike-account");
      const result = service.show({
        id: `menu-${Date.now()}`, accountId: "spike-account", kind: "test", title: "Chat Desktop Spike",
        body: "Локальный тест: откройте уведомление из центра ОС", route: { chatId: "spike-chat" },
        silent: true, expiresAt: Date.now() + 60_000,
      });
      diagnostic = result.accepted ? "Тест принят native API; проверьте центр уведомлений ОС" : `Тест не принят: ${result.reason ?? "unknown"}`;
    }) },
    { label: "Очистить уведомления", click: menuOperation(() => service.clear()) },
    { type: "separator" },
    { label: "Выход", accelerator: "CommandOrControl+Q", click: () => app.quit() },
  ];
  const applicationActions = [...actions];
  const applicationMenu: MenuItemConstructorOptions[] = [
    { label: "Chat Desktop Spike", submenu: applicationActions },
    { label: "Правка", submenu: [{ role: "undo" }, { role: "redo" }, { type: "separator" }, { role: "cut" }, { role: "copy" }, { role: "paste" }, { role: "selectAll" }] },
  ];
  if (process.platform === "darwin") {
    applicationActions.splice(-1, 0, { role: "hide", accelerator: "Command+H" }, { type: "separator" });
    applicationMenu.push({ label: "Окно", submenu: [{ role: "minimize", accelerator: "Command+M" }] });
  }
  appMenu = Menu.buildFromTemplate(applicationMenu);
  Menu.setApplicationMenu(appMenu);
  try {
    tray = new Tray(trayIcon());
    tray.setToolTip("Chat Desktop Spike — крестик скрывает; Выход завершает");
    trayMenu = Menu.buildFromTemplate(actions);
    tray.setContextMenu(trayMenu);
    tray.on("click", focusWindow);
  } catch { diagnostic = "Tray недоступен; используйте Dock/menu либо окно приложения"; }
  if (autostart) app.on("browser-window-focus", () => { if (!quitting) syncAutostart(readAutostart()); });
}

// Keep the tray/service alive even when renderer window.close() bypasses BrowserWindow's close event.
// Explicit Quit still proceeds through before-quit and will-quit without relying on window-all-closed.
app.on("window-all-closed", () => {});
app.on("before-quit", () => { quitting = true; serverPrompt?.abort(); proxyPrompt?.abort(); if (updateTimer) clearInterval(updateTimer); nativeUpdates?.dispose(); externalPrompt?.abort(); compatibilityDialog?.abort(); desktopAuth?.dispose(); notifications?.dispose(); });
app.on("will-quit", () => { tray?.destroy(); });

if (!app.requestSingleInstanceLock()) {
  app.quit();
} else {
  app.on("second-instance", () => focusWindow());
  void start().catch(() => {
    // Electron errors can contain URLs with authentication material; never print the raw exception.
    console.error(`Desktop startup failed at stage ${startupStage}`);
    dialog.showErrorBox("Chat Desktop Spike", `Запуск невозможен. Этап: ${startupStage}. Проверьте конфигурацию сборки и доступ к локальным настройкам. Адрес сервера должен быть HTTPS origin без пути, query, fragment и credentials. Если задан DESKTOP_APP_URL, проверьте его значение. Системный вход требует обновлённого сервера и отдельной проверки IdP.`);
    app.exit(1);
  });
}

async function start(): Promise<void> {
  setStartupStage("configuration");
  if (!runtimeConfiguration) throw new Error("Invalid desktop configuration");
  let config: RuntimeConfiguration = runtimeConfiguration;
  setStartupStage("waiting-app-ready");
  await app.whenReady();
  setStartupStage("app-ready");
  let proxySettings = defaultProxySettings;
  let proxyNeedsReset = false;
  if (!config.spike) {
    try { proxySettings = readProxySettings(proxySettingsPath()); }
    catch { proxyNeedsReset = true; }
  }
  if (!config.spike && process.env.DESKTOP_APP_URL === undefined) {
    setStartupStage("selecting-server");
    let selected = readServerSelection(serverSelectionPath());
    if (!selected) {
      const controller = new AbortController();
      serverPrompt = controller;
      try {
        selected = await selectServer({ initialURL: config.appURL, signal: controller.signal, switching: false, proxy: {
          current: proxySettings, needsReset: proxyNeedsReset,
          save(value) {
            proxySettings = writeProxySettings(proxySettingsPath(), value);
            proxyNeedsReset = false;
          },
        } });
        if (quitting || controller.signal.aborted) return;
        if (!selected) { app.quit(); return; }
        writeServerSelection(serverSelectionPath(), selected);
      } finally { if (serverPrompt === controller) serverPrompt = null; }
    }
    if (quitting) return;
    config = configuration(selected);
    runtimeConfiguration = config;
  }
  const os = platform();
  setStartupStage("creating-session");
  const ses = session.fromPartition(config.partition);
  const routes = proxyRoutes(proxySettings);
  let proxyUnavailable = proxyNeedsReset;
  if (routes.chat && !proxyUnavailable) {
    try { await ses.setProxy(routes.chat); }
    catch { proxyUnavailable = true; }
  }
  if (quitting) return;
  setStartupStage("installing-session-policy");
  installSessionPolicy(ses, config);
  const cookieBarrier = config.spike ? null : installAuthCookieBarrier(ses, () =>
    mainWindow && !mainWindow.isDestroyed() ? mainWindow.webContents.id : null);
  setStartupStage("session-policy-installed");
  setStartupStage("creating-notification-service");
  const permission = coordinateNotificationPermissionController(createNotificationPermissionController(os), () => !quitting);
  const service = new NotificationService({
    native: createElectronNotificationPort(os, undefined, () => !quitting && permission.current() === "granted"),
    store: new FileMetadataStore(join(app.getPath("userData"), "notifications", config.profileKey)),
    emit: (event) => emit(config, event), onActivate: focusWindow,
  });
  notifications = service;
  // Journal loading and central activation subscription run synchronously; OS history is best effort.
  // In particular, a pending macOS Notification.getHistory() must never gate creation of the app window.
  setStartupStage("starting-notification-history");
  const initialization = service.initialize().catch(() => {
    diagnostic = "Не удалось восстановить историю уведомлений; окно приложения продолжает работать";
  });
  if (os === "darwin") void initialization.then(() => permission.get(() => !quitting)).then((status) => {
    if (!quitting && status === "granted") void service.restoreNative();
  });
  setStartupStage("notification-history-requested");
  // Linux LauncherEntry is best effort: a successful API call does not prove a dock received it.
  const badge = os === "darwin" || os === "linux" || os === "win32";
  setStartupStage("registering-ipc");
  const updatePort = createElectronUpdatePort(proxyUnavailable ? { ...config, updateDistribution: null } : config,
    os, { window: () => mainWindow }, { metadata: routes.metadata, download: routes.download });
  const updates = new UpdateService({ platform: os, currentVersion: app.getVersion(), mode: updatePort.mode, port: updatePort.port,
    openRelease: (url) => shell.openExternal(url), prepareQuit: () => {
      const previous = quitting; quitting = true; externalPrompt?.abort(); compatibilityDialog?.abort();
      return () => { quitting = previous; };
    },
  });
  nativeUpdates = updates;
  registerIPC(config, service, badge, permission, updates);
  if (os === "linux" && !config.spike && process.env.APPIMAGE) {
    integrateLinuxDesktop = createLinuxDesktopIntegration({
      options: { platform: os, appImage: process.env.APPIMAGE, xdgDataHome: process.env.XDG_DATA_HOME,
        homeDirectory: app.getPath("home"), userDataDirectory: app.getPath("userData"), iconSourcePath: join(__dirname, "app-icon.png") },
      current: () => !quitting && Boolean(mainWindow && !mainWindow.isDestroyed()),
      confirm: async (description) => {
        const parent = mainWindow;
        if (quitting || !parent || parent.isDestroyed()) return false;
        focusWindow();
        const answer = await dialog.showMessageBox(parent, {
          type: "question", title: "Счётчик на панели", message: "Добавить Chat в меню приложений?",
          detail: `AppImage работает без установки. Для счётчика на панели KDE нужен пользовательский ярлык.\n\nФайл приложения: ${description.appImagePath}\nЯрлык: ${description.desktopPath}\nИконка: ${description.iconPath}\n\nПрава администратора не нужны. Настройки панели и чужие ярлыки не изменяются. Если переместить AppImage, ярлык потребуется обновить через это меню.`,
          buttons: ["Добавить ярлык", "Не сейчас"], defaultId: 1, cancelId: 1, noLink: true,
        });
        return answer.response === 0 && !quitting && mainWindow === parent && !parent.isDestroyed();
      },
      onResult: (result, manual) => {
        if (quitting) return;
        if (result === "registered") {
          diagnostic = "Ярлык добавлен. Счётчик зависит от настроек панели; старый закреплённый значок может потребовать перепривязки";
          applyBadge(latestBadgeCount);
          // KDE rebuilds its desktop-service cache asynchronously; replay the current account's latest count, not a captured value.
          for (const delay of [1000, 3000]) setTimeout(() => { if (!quitting) applyBadge(latestBadgeCount); }, delay).unref();
        } else if (result === "unchanged" && manual) diagnostic = "Ярлык уже настроен; проверьте разрешение счётчиков и закреплённый значок панели";
        if (manual && (result === "registered" || result === "unchanged")) {
          void dialog.showMessageBox({ type: "info", title: "Интеграция с панелью", message: diagnostic }).catch(() => { diagnostic = "Ярлык настроен; диалог результата недоступен"; });
        }
      },
      onError: (manual) => {
        diagnostic = "Не удалось добавить ярлык: проверьте доступ к пользовательскому каталогу и отсутствие чужого ярлыка с тем же именем";
        if (manual && !quitting) dialog.showErrorBox("Интеграция с панелью", diagnostic);
      },
    });
  }
  const createWindow = (showWhenReady: boolean): BrowserWindow => {
    setStartupStage("creating-window");
    const window = new BrowserWindow({
      width: 1100, height: 780, minWidth: 640, minHeight: 480, show: false, title: "Chat Desktop Spike",
      icon: join(__dirname, "app-icon.png"),
      webPreferences: {
        session: ses, preload: join(__dirname, "preload.cjs"),
        additionalArguments: [`${TRUSTED_ORIGIN_ARGUMENT}${config.trustedOrigin}`],
        nodeIntegration: false, nodeIntegrationInWorker: false, nodeIntegrationInSubFrames: false,
        contextIsolation: true, sandbox: true, webSecurity: true, allowRunningInsecureContent: false,
        webviewTag: false, navigateOnDragDrop: false,
      },
    });
    if (routes.restrictWebRTC) window.webContents.setWebRTCIPHandlingPolicy("disable_non_proxied_udp");
    mainWindow = window;
    if (os === "win32") {
      const replayBadge = () => { if (mainWindow === window && !window.isDestroyed()) applyBadge(latestBadgeCount); };
      replayBadge();
      window.on("show", replayBadge);
      window.once("ready-to-show", replayBadge);
    }
    if (os === "linux") window.on("show", () => {
      if (mainWindow === window && !window.isDestroyed()) applyBadge(latestBadgeCount);
    });
    window.on("focus", () => {
      void updates.check(true);
      if (os === "darwin") void permission.get(() => !quitting && mainWindow === window).then((status) => {
        if (!quitting && mainWindow === window && status === "granted") void service.restoreNative();
      });
    });
    setStartupStage("window-created");
    setStartupStage("installing-window-policy");
    installWindowPolicy(window, config, service, () => recoverRoot());
    setStartupStage("window-policy-installed");
    window.once("ready-to-show", () => {
      setStartupStage("window-ready");
      if (showWhenReady || pendingFocus) focusWindow();
      if (showWhenReady) void integrateLinuxDesktop?.();
    });
    return window;
  };
  const recoverHiddenRoot = (): void => {
    if (quitting || (mainWindow && !mainWindow.isDestroyed())) return;
    const window = createWindow(false);
    diagnostic = "Страница закрыла renderer; создано скрытое окно диагностики. Получение событий страницей приостановлено до «Перезагрузить клиент…»";
    // Never reload a self-closing page automatically: the replacement has no scripts or native bridge.
    void showErrorPage(window);
  };
  const recoverRoot = createHiddenRecoveryScheduler({
    hasWindow: () => Boolean(mainWindow && !mainWindow.isDestroyed()),
    isQuitting: () => quitting,
    schedule: (callback) => { setImmediate(callback); },
    recoverHidden: () => {
      try { recoverHiddenRoot(); }
      catch { diagnostic = "Не удалось восстановить скрытое окно; выберите «Открыть» или «Перезагрузить клиент…»"; }
    },
  });
  restoreMissingWindow = () => {
    try { recoverHiddenRoot(); }
    catch { diagnostic = "Не удалось восстановить окно; повторите действие через меню приложения"; return; }
    if (mainWindow && !mainWindow.isDestroyed()) focusWindow();
  };
  createWindow(true);
  const loadTarget = () => {
    const window = mainWindow && !mainWindow.isDestroyed() && !mainWindow.webContents.isDestroyed() ? mainWindow : createWindow(true);
    if (proxyUnavailable) {
      diagnostic = "Не удалось прочитать или применить настройки прокси. Подключение остановлено. Откройте «Настройки прокси…» в меню приложения.";
      void showErrorPage(window);
      return;
    }
    diagnostic = config.spike ? "Локальный сценарий D1; реальные сообщения не подключены" : "HTTPS оболочка; системный вход поддержан, IdP/deployment не проверены";
    void window.loadURL(config.appURL).catch((error: unknown) => {
      if (isAbortedNavigation(error)) return;
      const code = typeof error === "object" && error !== null && "errno" in error
        && typeof error.errno === "number" && Number.isSafeInteger(error.errno)
        && error.errno >= -100_000 && error.errno <= 0 ? error.errno : "unknown";
      console.error(`Desktop page load failed code=${code}`);
      return showErrorPage(window);
    });
  };
  if (!config.spike && !proxyUnavailable) {
    desktopAuth = new DesktopAuthService({
      appURL: config.appURL, platform: os, enabled: true,
      createAttempt: () => {
        let releaseBarrier: (() => void) | undefined;
        const ephemeral = routes.chat ? session.fromPartition(`chat-auth-${randomUUID()}`, { cache: false }) : undefined;
        const chatProxy = routes.chat;
        return createElectronAuthAttempt(config.appURL, ses, ephemeral, {
          async prepare() {
            if (!cookieBarrier) throw new AuthFailure("session-install-failed");
            releaseBarrier = cookieBarrier.begin();
            const window = mainWindow;
            if (!window || window.isDestroyed()) throw new AuthFailure("session-install-failed");
            rendererReady = false;
            service.setReady(false);
            window.webContents.stop();
            // Quiesce the previous account's DOM before touching cookies. Late old/SW responses
            // retain their blocked request generation even after the new root is loaded.
            await new Promise<void>((resolve, reject) => {
              let pending = true;
              const timer = setTimeout(() => {
                pending = false;
                if (!window.isDestroyed()) window.webContents.stop();
                reject(new AuthFailure("session-install-failed"));
              }, 10_000);
              timer.unref();
              void ses.closeAllConnections().then(() => {
                if (!pending || quitting || window !== mainWindow || window.isDestroyed()) throw new AuthFailure("session-install-failed");
                return window.loadURL(ERROR_URL);
              }).then(() => {
                pending = false; clearTimeout(timer); resolve();
              }, () => {
                pending = false; clearTimeout(timer); reject(new AuthFailure("session-install-failed"));
              });
            });
          },
          finish() { releaseBarrier?.(); releaseBarrier = undefined; },
        }, ephemeral && chatProxy ? () => ephemeral.setProxy(chatProxy) : undefined);
      },
      openBrowser: (url) => shell.openExternal(url),
      emit: (state) => handleAuthState(config, state),
      onCommitFailure: loadTarget,
      onSuccess: () => {
        notificationAccountGeneration++;
        externalPrompt?.abort();
        notificationAccount = null;
        try { service.setAccount(null); if (badge) applyBadge(0); }
        catch { diagnostic = "Вход завершён; не удалось очистить локальные уведомления предыдущего аккаунта"; }
        loadTarget();
      },
    });
  }
  setStartupStage("installing-menus");
  reloadClient = () => {
    if (reloadPrompt) return reloadPrompt;
    const operation = async () => {
      if (quitting) return;
      const window = mainWindow;
      const alive = Boolean(window && !window.isDestroyed());
      const contents = alive ? window?.webContents : undefined;
      const live = Boolean(contents && !contents.isDestroyed());
      const frame = live ? contents?.mainFrame : undefined;
      const url = live ? contents?.getURL() : undefined;
      const frameURL = frame?.url;
      const frameOrigin = frame?.origin;
      const navigation = mediaNavigationGeneration;
      const account = notificationAccountGeneration;
      if (live && contents?.isLoadingMainFrame()) return;
      const trusted = Boolean(frame && !frame.isDestroyed() && frame.url === url && isTrustedSender({
        expectedContents: true, mainFrame: frame.parent === null, frameOrigin: frame.origin, frameURL: frame.url,
      }, config.trustedOrigin));
      // Recovery never turns an arbitrary document into a reload target.
      if (live && !trusted && url !== ERROR_URL && url !== "about:blank" && url !== "") return;
      if (alive) focusWindow();
      const options: Electron.MessageBoxOptions = {
        type: "warning", title: "Перезагрузить клиент?", message: "Перезагрузить клиент?",
        detail: "Текущий звонок и передача файлов могут быть прерваны.",
        buttons: ["Перезагрузить", "Отмена"], defaultId: 1, cancelId: 1, noLink: true,
      };
      const answer = alive && window ? await dialog.showMessageBox(window, options) : await dialog.showMessageBox(options);
      if (answer.response !== 0 || quitting || window !== mainWindow || navigation !== mediaNavigationGeneration
        || account !== notificationAccountGeneration || alive !== Boolean(window && !window.isDestroyed())) return;
      if (live) {
        if (!window || !contents || window.webContents !== contents || contents.isDestroyed()
          || contents.isLoadingMainFrame() || contents.getURL() !== url || contents.mainFrame !== frame
          || !frame || frame.isDestroyed() || frame.url !== frameURL || frame.origin !== frameOrigin) return;
        if (trusted) {
          if (!isTrustedSender({ expectedContents: true, mainFrame: frame.parent === null,
            frameOrigin: frame.origin, frameURL: frame.url }, config.trustedOrigin)) return;
          contents.reloadIgnoringCache();
          return;
        }
      } else if (contents && !contents.isDestroyed()) return;
      loadTarget();
    };
    const pending = operation().finally(() => { if (reloadPrompt === pending) reloadPrompt = null; });
    reloadPrompt = pending;
    return pending;
  };
  installMenus(config, service, reloadClient);
  powerMonitor.on("resume", () => {
    emit(config, { type: "window-state", state: windowState() });
    emit(config, { type: "resume" });
  });
  app.on("activate", focusWindow);
  setStartupStage("loading-target");
  loadTarget();
  setStartupStage("load-requested");
  void updates.check(true);
  updateTimer = setInterval(() => { void updates.check(true); }, UPDATE_INTERVAL);
  updateTimer.unref();
  if (pendingFocus) focusWindow();
}
