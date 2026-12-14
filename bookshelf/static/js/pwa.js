// Registers the service worker, which makes Bookshelf installable as an app (PWA), and has it
// keep books on the device for reading offline. Only the installed app keeps books; see sw.js.
// (To try it in a normal tab: localStorage["bookshelf-keep-offline"] = "1".)
(() => {
  let override = false;
  try {
    override = localStorage.getItem("bookshelf-keep-offline") === "1";
  } catch {
    // storage blocked
  }
  // Read once, while loading: later, "fullscreen" may just be a full-screen tab.
  const app =
    override ||
    navigator.standalone === true ||
    (matchMedia("(display-mode: standalone), (display-mode: fullscreen)").matches &&
      !document.fullscreenElement);

  window.bookshelfApp = {
    installed: () => app && "serviceWorker" in navigator && "caches" in window,
    async sync() {
      const registration = await navigator.serviceWorker.ready;
      registration.active?.postMessage({ type: "keep-offline" });
    },
  };

  // In full screen (the installed app, or a full-screen tab) the page reaches into the strip by the
  // camera (viewport-fit=cover). Chromium decides that only when viewport-fit or full screen
  // changes, so when Android resets it, a black strip stays where the status bar was. Setting
  // viewport-fit to auto and back has Chromium decide again.
  const viewport = document.querySelector('meta[name="viewport"]');
  let nudgedAt = null;
  let settle;
  const reachEdges = () => {
    if (!viewport || !matchMedia("(display-mode: fullscreen)").matches) return;
    const { clientWidth: width, clientHeight: height } = document.documentElement;
    if (screen.width - width < 8 && screen.height - height < 8) {
      nudgedAt = null;
    } else if (nudgedAt !== `${width}x${height}`) {
      // once per size: where it can't help (Brave's gap at the bottom, split screen) it stops
      nudgedAt = `${width}x${height}`;
      const content = viewport.content;
      viewport.content = content.replace("viewport-fit=cover", "viewport-fit=auto");
      viewport.content = content;
    }
  };
  const later = () => {
    clearTimeout(settle);
    settle = setTimeout(reachEdges, 300); // once a rotation or the system bars have settled
  };
  addEventListener("resize", later);
  later();

  if (!("serviceWorker" in navigator)) return;
  window.addEventListener("load", () => {
    navigator.serviceWorker.register("/sw.js").catch(() => {});
    if (!window.bookshelfApp.installed()) return;
    navigator.storage?.persist?.().catch(() => {}); // ask the browser not to clear the books
    window.bookshelfApp.sync();
  });
})();
