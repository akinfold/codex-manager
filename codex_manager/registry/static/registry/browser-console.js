const consoleElement = document.querySelector("#browser-console");
const status = document.querySelector("#browser-status");

if (consoleElement && status) {
  try {
    const { default: RFB } = await import(consoleElement.dataset.rfb);
    const endpoint = new URL(consoleElement.dataset.path, window.location.href);
    endpoint.protocol = window.location.protocol === "https:" ? "wss:" : "ws:";
    const consoleSession = new RFB(consoleElement, endpoint.href);
    consoleSession.scaleViewport = true;
    consoleSession.clipViewport = true;
    consoleSession.addEventListener("connect", () => {
      status.textContent = "Connected. Select the browser to start typing.";
    });
    consoleSession.addEventListener("disconnect", () => {
      status.textContent = "Browser disconnected. Refresh this page to reconnect.";
    });
    window.addEventListener("pagehide", () => consoleSession.disconnect(), { once: true });
  } catch {
    status.textContent = "The browser could not connect. Refresh this page to try again.";
  }
}
