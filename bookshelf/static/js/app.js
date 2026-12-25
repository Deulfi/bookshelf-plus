/* Small enhancements of the server-rendered pages. */
(() => {
  "use strict";

  const UPLOAD_URL = "/api/books";
  const PARALLEL_UPLOADS = 2;
  const AUTO_HIDE_MS = 4000;

  const $ = (selector, root = document) => root.querySelector(selector);

  /* ---------- Dialogs, copy buttons, upload trigger ---------- */

  // A dialog re-rendered with a validation error opens again by itself.
  document.querySelectorAll("dialog[data-open]").forEach((dialog) => dialog.showModal());

  // "Saved" messages asked for by a query parameter ("?naming=saved"): drop the parameter from the
  // address, so a reload does not show the message again, and fade the message out.
  const flashes = document.querySelectorAll(".alert[data-flash]");
  if (flashes.length) {
    const url = new URL(location.href);
    flashes.forEach((flash) => url.searchParams.delete(flash.dataset.flash));
    history.replaceState(history.state, "", url);
    setTimeout(() => {
      flashes.forEach((flash) => {
        flash.style.height = `${flash.offsetHeight}px`; // a start value the height can shrink from
        flash.getBoundingClientRect(); // apply it before the class sets the end values
        flash.classList.add("is-fading");
        setTimeout(() => flash.remove(), 450); // after the transition (or at once without one)
      });
    }, AUTO_HIDE_MS);
  }

  document.addEventListener("click", (event) => {
    const target = event.target;

    // Clicking the backdrop of a modal dialog closes it.
    if (target instanceof HTMLDialogElement) {
      target.close();
      return;
    }
    const opener = target.closest("[data-dialog-open]");
    if (opener) {
      document.getElementById(opener.dataset.dialogOpen)?.showModal();
      return;
    }
    if (target.closest("[data-dialog-close]")) {
      target.closest("dialog")?.close();
      return;
    }
    const copyButton = target.closest("[data-copy]");
    if (copyButton) {
      copyText(copyButton.dataset.copy).then(() => flashCopied(copyButton));
      return;
    }
    const tokenButton = target.closest("[data-naming-token]");
    if (tokenButton) {
      insertToken(tokenButton.dataset.namingToken);
      return;
    }
    if (target.closest("[data-upload-trigger]")) {
      $("#upload-input")?.click();
      return;
    }
    const scanButton = target.closest("[data-scan-trigger]");
    if (scanButton) scanLibrary(scanButton);
  });

  /* ---------- Library scan (files added to or removed from the library folder) ---------- */

  const SCAN_URL = "/api/library/scan";

  async function scanLibrary(button) {
    if (button.classList.contains("is-busy")) return;
    button.classList.add("is-busy");
    button.disabled = true;
    try {
      const ask = async (method) => (await fetch(SCAN_URL, { method })).json();
      let status = await ask("POST");
      if (status.error && status.started === undefined) throw new Error(status.error);
      // Another user's scan can be running: it doesn't look into this user's folder.
      const before = status.finished;
      while (status.finished === before) {
        await new Promise((resolve) => setTimeout(resolve, 1000));
        status = await ask(status.running ? "GET" : "POST");
      }
      if (status.error) throw new Error(status.error);
      const changes = [];
      if (status.imported) changes.push(`${status.imported} added`);
      if (status.removed) changes.push(`${status.removed} removed`);
      toast(changes.length ? `Scan finished: ${changes.join(", ")}.` : "Scan finished: no changes.");
      if (changes.length) refreshLibrary();
    } catch (error) {
      toast(`Scan failed: ${error.message}`, true);
    } finally {
      button.classList.remove("is-busy");
      button.disabled = false;
    }
  }

  function refreshLibrary() {
    if (!$("#library") || !window.htmx) return;
    window.htmx.ajax("GET", location.pathname + location.search, {
      target: "#library",
      swap: "outerHTML",
    });
  }

  /** With `stays` it has a close button and only goes away with it or when the page changes. */
  function toast(message, isError = false, stays = false) {
    const element = document.createElement("div");
    element.className = isError ? "toast toast-error" : "toast";
    element.setAttribute("role", "status");
    element.textContent = message;
    const close = () => element.remove();
    if (stays) {
      const button = document.createElement("button");
      button.type = "button";
      button.className = "icon-btn toast-close";
      button.setAttribute("aria-label", "Close");
      button.textContent = "×";
      button.addEventListener("click", close);
      window.addEventListener("pagehide", close); // or the browser's Back button shows it again
      element.append(button);
    } else {
      setTimeout(close, AUTO_HIDE_MS);
    }
    document.body.append(element);
  }

  // A response can ask for one with the HX-Trigger header. It stays: a fetch takes minutes, so
  // nobody may be looking when it ends.
  document.addEventListener("toast", ({ detail }) => toast(detail.message, detail.error, true));

  /* ---------- Rows that scroll sideways ---------- */

  // Horizontally scrolling areas that should start at their end (e.g. the reading calendar).
  document.querySelectorAll("[data-scroll-end]").forEach((element) => {
    element.scrollLeft = element.scrollWidth;
  });

  // Continue reading: page dots next to the title (one per screenful, click to jump)
  // and dragging with the mouse. Touch keeps native swiping. Rebuilt after htmx swaps the library.
  function hscrollPages(track) {
    const max = track.scrollWidth - track.clientWidth;
    return max > 2 ? Math.ceil(track.scrollWidth / track.clientWidth - 0.05) : 1;
  }
  function updateHscroll(box) {
    const track = box.querySelector("[data-hscroll-track]");
    const dots = box.querySelector("[data-hscroll-dots]");
    if (!track || !dots) return;
    const pages = hscrollPages(track);
    track.classList.toggle("can-drag", pages > 1);
    dots.hidden = pages < 2;
    if (dots.children.length !== pages) {
      dots.replaceChildren(
        ...Array.from({ length: pages }, (_, page) => {
          const dot = document.createElement("button");
          dot.type = "button";
          dot.className = "hscroll-dot";
          dot.dataset.hscrollPage = page;
          dot.setAttribute("aria-label", `Page ${page + 1} of ${pages}`);
          return dot;
        }),
      );
    }
    const max = track.scrollWidth - track.clientWidth;
    const current = max > 0 ? Math.round((track.scrollLeft / max) * (pages - 1)) : 0;
    [...dots.children].forEach((dot, page) => dot.setAttribute("aria-current", String(page === current)));
  }
  // The book page's series row starts with the current book in view.
  document.querySelectorAll(".series-row").forEach((track) => {
    const current = track.querySelector(".is-current");
    if (current) track.scrollLeft = current.offsetLeft - (track.clientWidth - current.offsetWidth) / 2;
  });
  const updateAllHscroll = () => document.querySelectorAll("[data-hscroll]").forEach(updateHscroll);
  updateAllHscroll();
  window.addEventListener("resize", updateAllHscroll);
  document.body.addEventListener("htmx:afterSettle", updateAllHscroll);

  document.addEventListener(
    "scroll",
    (event) => {
      const box = event.target.closest?.("[data-hscroll]");
      if (box) updateHscroll(box);
    },
    true,
  );
  document.addEventListener("click", (event) => {
    const dot = event.target.closest("[data-hscroll-page]");
    if (!dot) return;
    const track = dot.closest("[data-hscroll]").querySelector("[data-hscroll-track]");
    const pages = hscrollPages(track);
    const max = track.scrollWidth - track.clientWidth;
    track.scrollTo({ left: (max * Number(dot.dataset.hscrollPage)) / (pages - 1), behavior: "smooth" });
  });

  let drag = null;
  document.addEventListener("pointerdown", (event) => {
    const track = event.target.closest?.("[data-hscroll-track].can-drag");
    if (!track || event.pointerType !== "mouse" || event.button !== 0) return;
    drag = { track, x: event.clientX, left: track.scrollLeft, moved: false };
  });
  document.addEventListener("pointermove", (event) => {
    if (!drag) return;
    const dx = event.clientX - drag.x;
    if (!drag.moved && Math.abs(dx) < 6) return; // a click, not a drag
    drag.moved = true;
    drag.track.classList.add("is-dragging");
    drag.track.scrollLeft = drag.left - dx;
  });
  const endDrag = () => {
    if (!drag) return;
    const { track, moved } = drag;
    drag = null;
    if (!moved) return;
    // Let the click that ends a drag pass without opening the card under the mouse.
    setTimeout(() => track.classList.remove("is-dragging"), 0);
  };
  document.addEventListener("pointerup", endDrag);
  document.addEventListener("pointercancel", endDrag);
  // Covers and links would otherwise start a native image/link drag.
  document.addEventListener("dragstart", (event) => {
    if (event.target.closest?.("[data-hscroll-track].can-drag")) event.preventDefault();
  });

  /* ---------- Web novel imports ---------- */

  // A running import replaces its card every few seconds: keep an opened log open.
  let openLog = null; // id of the card being replaced, if its log is open
  document.body.addEventListener("htmx:beforeSwap", (event) => {
    const card = event.detail.target;
    openLog = card.querySelector(":scope > .webnovel-log[open]") ? card.id : null;
  });
  document.body.addEventListener("htmx:afterSwap", () => {
    const log = openLog && document.getElementById(openLog)?.querySelector(".webnovel-log");
    if (log) log.open = true;
  });

  /* ---------- Forms ---------- */

  document.addEventListener("submit", (event) => {
    const message = event.target.dataset.confirm;
    if (message && !window.confirm(message)) event.preventDefault();
  });

  // File naming card: put a token at the cursor of the pattern field (the input event updates
  // the preview through htmx).
  function insertToken(token) {
    const field = $("#naming-pattern");
    if (!field) return;
    const start = field.selectionStart ?? field.value.length;
    const end = field.selectionEnd ?? start;
    field.setRangeText(token, start, end, "end");
    field.focus();
    field.dispatchEvent(new Event("input", { bubbles: true }));
  }

  /* ---------- Match existing books (settings): which books to move ---------- */

  // The list loads while scrolling. With "All" ticked the form sends the books to leave out,
  // otherwise the books to move, so rows that were never loaded follow the "All" box.
  const renameForm = $("[data-rename]");
  if (renameForm) {
    const all = $("[data-rename-all]", renameForm);
    const submit = $("[data-rename-submit]", renameForm);
    const rows = () => [...renameForm.querySelectorAll("[data-rename-book]")];
    const update = () => {
      const ids = rows().filter((row) => row.checked !== all.checked).map((row) => row.value);
      const count = all.checked ? Number(renameForm.dataset.total) - ids.length : ids.length;
      all.indeterminate = ids.length > 0;
      renameForm.elements.mode.value = all.checked ? "all" : "only";
      renameForm.elements.ids.value = ids.join(",");
      submit.disabled = count < 1;
      submit.textContent = `Move ${count.toLocaleString("en")} ${count === 1 ? "book" : "books"}`;
    };
    renameForm.addEventListener("change", (event) => {
      if (event.target === all) rows().forEach((row) => { row.checked = all.checked; });
      update();
    });
    // New rows arrive ticked; they start out like the "All" box.
    renameForm.addEventListener("htmx:beforeSwap", (event) => {
      if (!all.checked) {
        event.detail.serverResponse = event.detail.serverResponse.replaceAll(" checked>", ">");
      }
    });
    renameForm.addEventListener("htmx:afterSettle", update);
    window.addEventListener("pageshow", update); // also after the browser's Back button
    update();
  }

  /* ---------- Progress dialog: pick the chapter from a list ---------- */

  // The list follows the number field: opening it or typing shows that chapter, clicking a
  // chapter fills in its number.
  const chapterList = $("#chapter-list");
  if (chapterList) {
    const field = $("#progress-chapter");
    const toggle = $("[data-chapter-list]");
    const showCurrent = () => {
      $("[aria-current]", chapterList)?.removeAttribute("aria-current");
      const current = $(`[data-chapter="${Number(field.value)}"]`, chapterList);
      if (!current) return;
      current.setAttribute("aria-current", "true");
      // Not scrollIntoView: that would also scroll the dialog away from the field.
      chapterList.scrollTop = current.offsetTop - (chapterList.clientHeight - current.offsetHeight) / 2;
    };
    toggle.addEventListener("click", () => {
      chapterList.hidden = !chapterList.hidden;
      toggle.setAttribute("aria-expanded", String(!chapterList.hidden));
      showCurrent();
    });
    chapterList.addEventListener("htmx:afterSettle", showCurrent);
    field.addEventListener("input", showCurrent);
    chapterList.addEventListener("click", (event) => {
      const chapter = event.target.closest("[data-chapter]");
      if (!chapter) return;
      field.value = chapter.dataset.chapter;
      $("[aria-current]", chapterList)?.removeAttribute("aria-current");
      chapter.setAttribute("aria-current", "true");
    });
  }

  async function copyText(text) {
    if (navigator.clipboard && window.isSecureContext) {
      return navigator.clipboard.writeText(text);
    }
    // Fallback for plain-HTTP origins (typical for LAN servers).
    const area = Object.assign(document.createElement("textarea"), { value: text });
    area.style.cssText = "position:fixed;opacity:0";
    document.body.append(area);
    area.select();
    document.execCommand("copy");
    area.remove();
  }

  function flashCopied(button) {
    const label = button.querySelector("span");
    const original = label?.textContent;
    button.classList.add("is-copied");
    if (label) label.textContent = "Copied";
    setTimeout(() => {
      button.classList.remove("is-copied");
      if (label) label.textContent = original;
    }, 1600);
  }

  /* ---------- Uploads ---------- */

  const input = $("#upload-input");
  const panel = $(".upload-panel");
  const overlay = $(".drop-overlay");
  if (!input || !panel || !overlay) return;

  const list = $(".upload-list", panel);
  const title = $(".upload-title", panel);
  const queue = [];
  const stats = { total: 0, finished: 0, added: 0, failed: 0 };
  let active = 0;
  let hideTimer = null;

  input.addEventListener("change", () => {
    enqueue(input.files);
    input.value = "";
  });

  $(".upload-close", panel).addEventListener("click", () => {
    if (active || queue.length) panel.hidden = true;
    else resetPanel();
  });

  function enqueue(files) {
    if (!files || !files.length) return;
    clearTimeout(hideTimer);
    panel.hidden = false;
    for (const file of files) {
      queue.push({ file, row: addRow(file) });
      stats.total += 1;
    }
    updateTitle();
    pump();
  }

  function addRow(file) {
    const row = document.createElement("li");
    row.className = "upload-item";
    row.innerHTML =
      '<div class="upload-row"><span class="upload-name"></span>' +
      '<span class="upload-state">Waiting…</span></div>' +
      '<div class="progress"><span style="width:0%"></span></div>';
    $(".upload-name", row).textContent = file.name;
    list.append(row);
    return row;
  }

  function pump() {
    while (active < PARALLEL_UPLOADS && queue.length) {
      const job = queue.shift();
      active += 1;
      upload(job).then(() => {
        active -= 1;
        stats.finished += 1;
        updateTitle();
        if (active === 0 && queue.length === 0) allDone();
        else pump();
      });
    }
  }

  function upload({ file, row }) {
    return new Promise((resolve) => {
      const bar = $(".progress span", row);
      const state = $(".upload-state", row);
      const xhr = new XMLHttpRequest();
      const form = new FormData();
      form.append("file", file);

      xhr.upload.addEventListener("progress", (event) => {
        if (!event.lengthComputable) return;
        const percent = Math.round((event.loaded / event.total) * 100);
        bar.style.width = `${percent}%`;
        state.textContent = percent < 100 ? `${percent}%` : "Processing…";
      });
      xhr.addEventListener("load", () => {
        let data = {};
        try {
          data = JSON.parse(xhr.responseText);
        } catch {
          /* non-JSON error page */
        }
        if (xhr.status === 201) {
          stats.added += 1;
          finishRow(row, "done", "Added");
        } else if (xhr.status === 409) {
          finishRow(row, "skipped", "Already in library");
        } else {
          stats.failed += 1;
          finishRow(row, "error", data.error || data.detail || `Failed (${xhr.status})`);
        }
        resolve();
      });
      xhr.addEventListener("error", () => {
        stats.failed += 1;
        finishRow(row, "error", "Network error");
        resolve();
      });

      state.textContent = "0%";
      xhr.open("POST", UPLOAD_URL);
      xhr.setRequestHeader("Accept", "application/json");
      xhr.send(form);
    });
  }

  function finishRow(row, kind, text) {
    row.classList.add(`is-${kind}`);
    $(".upload-state", row).textContent = text;
    $(".progress span", row).style.width = "100%";
  }

  function updateTitle() {
    const running = active > 0 || queue.length > 0;
    title.textContent = running
      ? `Uploading… ${stats.finished} of ${stats.total} done`
      : `${stats.added} of ${stats.total} added`;
  }

  function allDone() {
    if (stats.added) refreshLibrary();
    if (stats.failed === 0) hideTimer = setTimeout(resetPanel, AUTO_HIDE_MS);
  }

  function resetPanel() {
    panel.hidden = true;
    list.replaceChildren();
    Object.assign(stats, { total: 0, finished: 0, added: 0, failed: 0 });
  }

  /* ---------- Drag & drop anywhere on the page ---------- */

  let dragDepth = 0;
  const hasFiles = (event) => Array.from(event.dataTransfer?.types || []).includes("Files");

  window.addEventListener("dragenter", (event) => {
    if (!hasFiles(event)) return;
    event.preventDefault();
    dragDepth += 1;
    overlay.hidden = false;
  });
  window.addEventListener("dragover", (event) => {
    if (hasFiles(event)) event.preventDefault();
  });
  window.addEventListener("dragleave", (event) => {
    if (!hasFiles(event)) return;
    dragDepth = Math.max(0, dragDepth - 1);
    if (dragDepth === 0) overlay.hidden = true;
  });
  window.addEventListener("drop", (event) => {
    if (!hasFiles(event)) return;
    event.preventDefault();
    dragDepth = 0;
    overlay.hidden = true;
    collectDropped(event.dataTransfer).then(enqueue);
  });

  /* A dropped folder shows up as a zero-byte "file" that never uploads, so walk folders and
     pick out the books inside, without those the browser can't read. Entries must be read
     synchronously, before the first await. */
  const bookExtensions = input.accept.split(",");
  const isBook = (file) => bookExtensions.includes(`.${file.name.split(".").pop().toLowerCase()}`);

  async function collectDropped(dataTransfer) {
    const entries = Array.from(dataTransfer.items || [])
      .map((item) => item.webkitGetAsEntry?.())
      .filter(Boolean);
    if (!entries.length) return Array.from(dataTransfer.files);
    const files = [];
    const walk = async (entry) => {
      if (entry.isFile) {
        const file = await new Promise((resolve) => entry.file(resolve, () => resolve(null)));
        if (file && isBook(file)) files.push(file);
      } else if (entry.isDirectory) {
        const reader = entry.createReader();
        let batch;
        do {
          batch = await new Promise((resolve) => reader.readEntries(resolve, () => resolve([])));
          for (const child of batch) await walk(child);
        } while (batch.length);
      }
    };
    for (const entry of entries) await walk(entry);
    return files;
  }
})();
