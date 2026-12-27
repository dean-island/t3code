// Preload installs desktopBridge before web code runs, so module-load detection is reliable.
export const isElectron = typeof window !== "undefined" && window.desktopBridge !== undefined;

// The desktop bundle identifies the build independently of the connected server.
const bridge = typeof window === "undefined" ? undefined : window.desktopBridge;
export const isLocalDesktopBuild =
  bridge !== undefined && "isLocalBuild" in bridge && bridge.isLocalBuild === true;
