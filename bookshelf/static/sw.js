/* Bookshelf service worker. Two caches:
 *
 * - STATIC: versioned assets under /static/ (?v=<hash>), which never change under a given URL.
 * - OFFLINE: for the installed app only (pages ask for it with a "keep-offline" message, see
 *   js/pwa.js): the books opened last and those marked with "Send to reader", their covers, the
 *   reader page without a book, and the list of saved books. Signing out deletes it.
 *
 * When the server can't be reached, page loads are answered from OFFLINE: starting the app
 * opens the book read last, /read/<id> opens a saved book, anything else shows the list. A saved
 * book doesn't wait for a slow server either.
 *
 * Bump STATIC to retire old entries (e.g. after replacing unversioned icons). */
const STATIC = "bookshelf-static-v2";
const OFFLINE = "bookshelf-offline-v1"; // also in js/reader/offline.js
const INDEX = "/offline/index.json"; // {user, books: {id: book}}
const OPENED = "/offline/opened.json"; // ids of the books opened last, written by the reader
const READER = "/offline/read";
const LIST = "/offline";
const MAX_BYTES = 1024 ** 3; // the book being read is kept even if it is larger
const UNREACHABLE = [502, 503, 504]; // a proxy answers, Bookshelf doesn't

self.addEventListener("install", (event) => {
  self.skipWaiting();
  // Nothing here answers a PUT, and on the way through here the last report of a reader that is
  // being closed often gets lost. Only Chrome can skip the worker; elsewhere the report arrives
  // with the next page (js/reader/unsynced.js).
  event.addRoutes?.({ condition: { requestMethod: "PUT" }, source: "network" });
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    (async () => {
      const keys = await caches.keys();
      const old = keys.filter((key) => key !== STATIC && key !== OFFLINE);
      await Promise.all(old.map((key) => caches.delete(key)));
      await self.clients.claim();
    })(),
  );
});

self.addEventListener("message", (event) => {
  if (event.data?.type === "keep-offline") event.waitUntil(requestUpdate());
});

self.addEventListener("fetch", (event) => {
  const { request } = event;
  const url = new URL(request.url);
  if (url.origin !== self.location.origin) return;
  const path = url.pathname;
  if (request.method === "POST" && path === "/logout") event.waitUntil(forgetBooks());
  if (request.method !== "GET") return;
  // "Connect to library" (offline.html): only the browser can show why the server is out of reach,
  // such as a certificate it doesn't trust, and only for a page load it makes itself.
  if (url.searchParams.has("direct")) return;

  if (path.startsWith("/static/")) {
    if (url.searchParams.has("v")) event.respondWith(staticFile(request));
  } else if (/^\/books\/\d+\/cover$|^\/reader\/(fonts|plugins)\//.test(path)) {
    event.respondWith(savedOrFetched(request));
  } else if (
    request.mode === "navigate" &&
    !/^\/(api|opds|webdav)(\/|$)|^\/books\/\d+\/file$/.test(path)
  ) {
    event.respondWith(page(request, url));
  }
});

async function staticFile(request) {
  const cache = await caches.open(STATIC);
  const cached = await cache.match(request);
  if (cached) return cached;
  const response = await fetch(request);
  if (response.ok) cache.put(request, response.clone()).catch(() => {});
  return response;
}

const saved = (url) => caches.match(url, { cacheName: OFFLINE });

async function savedJSON(url, fallback) {
  const response = await saved(url);
  return response ? response.json() : fallback;
}

async function savedOrFetched(request) {
  return (await saved(request.url)) ?? fetch(request);
}

// ---------- pages ----------

async function page(request, url) {
  const { books } = await savedJSON(INDEX, { books: {} });
  if (!Object.keys(books).length) return fetch(request);
  const book = books[url.pathname.match(/^\/read\/(\d+)$/)?.[1]];
  const reader = await saved(READER);
  if (reader && book && url.searchParams.has("offline")) return reader;

  // Away from home there may be a network but no way to the server: requests then hang. The
  // server's page is better than a saved one (it has the newest settings and version of the
  // book), so it gets a moment even if the book is here.
  const usuallyFast = url.pathname === "/" || /^\/(read|books)\/\d+$/.test(url.pathname);
  const patience = reader && book && !book.outdated ? 1000 : usuallyFast ? 4000 : 10000;
  const network = fetch(request);
  const response = await Promise.race([
    network.catch(() => null),
    new Promise((resolve) => setTimeout(resolve, patience, null)),
  ]);
  if (response && !UNREACHABLE.includes(response.status)) return response;

  // The app was started (this is not a link back to the library): go on reading.
  if (reader && url.pathname === "/" && !request.referrer.startsWith(self.location.origin)) {
    const last = await lastRead(books);
    if (last) return Response.redirect(`/read/${last}?offline=1`);
  }
  if (reader && book) return reader;
  return (await saved(LIST)) ?? network;
}

async function lastRead(books) {
  const opened = (await savedJSON(OPENED, [])).find((id) => books[id]);
  if (opened) return opened;
  const read = Object.values(books).filter((book) => book.position?.timestamp);
  return read.sort((a, b) => b.position.timestamp - a.position.timestamp)[0]?.id;
}

// ---------- saved books ----------

let epoch = 0; // goes up when the books are deleted, which stops an update under way
let updating = null;
let again = false;

async function forgetBooks() {
  epoch++;
  await caches.delete(OFFLINE);
}

/** Update the saved books; a request during an update runs one more afterwards. */
function requestUpdate() {
  again = true;
  updating ??= (async () => {
    try {
      while (again) {
        again = false;
        await updateBooks().catch((error) => console.warn("[offline]", error));
      }
    } finally {
      updating = null;
    }
  })();
  return updating;
}

/** Fetch one of our own responses; a redirect (to a login page) or an error throws. */
async function get(url, options) {
  const response = await fetch(url, options);
  if (!response.ok || response.redirected) throw new Error(`${url}: HTTP ${response.status}`);
  return response;
}

const fileOf = (book) => `/offline/file/${book.document}-${book.size}`;

async function updateBooks() {
  const started = epoch;
  const query = (await savedJSON(OPENED, [])).map((id) => `opened=${id}`).join("&");
  const wanted = await (await get(`/api/offline?${query}`, { cache: "no-store" })).json();
  if (started !== epoch) return;

  let before = await savedJSON(INDEX, { user: wanted.user, books: {} });
  if (before.user !== wanted.user) {
    await caches.delete(OFFLINE); // another user's books
    before = { books: {} };
  }
  const put = async (url, response) => {
    const cache = await caches.open(OFFLINE);
    if (started === epoch) await cache.put(url, response);
    if (started !== epoch) {
      await caches.delete(OFFLINE);
      throw new Error("signed out");
    }
  };
  const putMissing = async (url, source = url) => {
    if (!(await saved(url))) await put(url, await get(source));
  };

  // The index first: the rest can take long, and a book opened meanwhile should know where
  // other devices are, and that there is a new version of it.
  let bytes = 0;
  const chosen = wanted.books.filter((book, i) => {
    if (i > 0 && bytes + book.size > MAX_BYTES) return false;
    bytes += book.size;
    return true;
  });
  const books = {};
  for (const book of chosen) {
    // Until a new version is downloaded, the old one stays readable.
    const old = before.books[book.id];
    if (!old) continue;
    const current = fileOf(old) === fileOf(book);
    books[book.id] = current ? book : { ...old, position: book.position, outdated: true };
  }
  const writeIndex = () =>
    put(INDEX, new Response(JSON.stringify({ user: wanted.user, books })));
  await writeIndex();

  // The two pages, after everything they load.
  const keep = new Set([INDEX, OPENED, READER, LIST, ...wanted.fonts]);
  for (const url of [READER, LIST]) {
    const response = await get(url, { cache: "no-store" });
    const html = await response.clone().text();
    const links = html.matchAll(/"(\/(?:static|reader\/plugins)\/[^"]+\?v=[^"]+)"/g);
    const files = new Set(Array.from(links, (match) => match[1]));
    const assets = await caches.open(STATIC);
    await Promise.all(
      [...files].map(async (file) => {
        if (file.startsWith("/static/")) {
          if (!(await assets.match(file))) await assets.put(file, await get(file));
        } else {
          keep.add(file);
          await putMissing(file);
        }
      }),
    );
    await put(url, response);
  }
  for (const url of wanted.fonts) {
    await get(url)
      .then((response) => put(url, response))
      .catch((error) => console.warn("[offline]", error));
  }

  const dropOthers = async () => {
    const used = [...chosen, ...Object.values(books)].flatMap((b) => [fileOf(b), b.cover]);
    const urls = new Set([...keep, ...used]);
    const cache = await caches.open(OFFLINE);
    for (const request of await cache.keys()) {
      const url = new URL(request.url);
      if (!urls.has(url.pathname + url.search)) await cache.delete(request);
    }
  };
  await dropOthers(); // makes room for the downloads

  for (const book of chosen) {
    if (started !== epoch) return;
    try {
      if (book.cover) await putMissing(book.cover).catch(() => {});
      await putMissing(fileOf(book), book.fileUrl);
      books[book.id] = book;
      await writeIndex();
    } catch (error) {
      console.warn("[offline] could not save", book.title, error);
    }
  }
  if (started === epoch) await dropOthers();
}
