document.addEventListener("DOMContentLoaded", () => {
  // 1. KaTeX math rendering
  if (typeof renderMathInElement === "function") {
    document.querySelectorAll(".math").forEach((el) => {
      renderMathInElement(el, {
        delimiters: [
          { left: "$$", right: "$$", display: true },
          { left: "\\[", right: "\\]", display: true },
          { left: "$", right: "$", display: false },
          { left: "\\(", right: "\\)", display: false },
        ],
        throwOnError: false,
      });
    });
  }

  // 2. Highlight static code blocks (problem hints, submission source)
  if (typeof hljs !== "undefined") {
    document.querySelectorAll("pre.source code, .md pre code").forEach((el) => {
      hljs.highlightElement(el);
    });
  }

  // 3. Copy sample input/output buttons
  document.querySelectorAll("button.copy").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const target = document.getElementById(btn.dataset.target);
      if (!target) return;
      try {
        await navigator.clipboard.writeText(target.textContent);
        const orig = btn.textContent;
        btn.textContent = "복사됨";
        setTimeout(() => (btn.textContent = orig), 1200);
      } catch {
        // Clipboard API may be unavailable on non-HTTPS origins
      }
    });
  });

  // 4. Lightweight code editor with highlight.js overlay
  const editor = document.querySelector("[data-editor]");
  if (editor) {
    const ta = editor.querySelector(".editor-input");
    const pre = editor.querySelector(".editor-hl");
    const code = pre.querySelector("code");
    const langSel = document.getElementById("language");

    const escapeHtml = (s) =>
      s.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");

    const syncHighlight = () => {
      if (typeof hljs === "undefined") {
        editor.classList.add("no-hl");
        return;
      }
      editor.classList.remove("no-hl");
      const opt = langSel ? langSel.selectedOptions[0] : null;
      const lang = opt && opt.dataset.hljs ? opt.dataset.hljs : "plaintext";
      const text = ta.value.endsWith("\n") ? ta.value + " " : ta.value;
      try {
        code.innerHTML = hljs.highlight(text, { language: lang }).value;
      } catch {
        code.innerHTML = escapeHtml(text);
      }
    };

    const syncScroll = () => {
      pre.scrollTop = ta.scrollTop;
      pre.scrollLeft = ta.scrollLeft;
    };

    ta.addEventListener("input", () => {
      syncHighlight();
      syncScroll();
    });
    ta.addEventListener("scroll", syncScroll);
    ta.addEventListener("keydown", (e) => {
      if (e.key === "Tab") {
        e.preventDefault();
        const start = ta.selectionStart;
        const end = ta.selectionEnd;
        ta.value = ta.value.slice(0, start) + "    " + ta.value.slice(end);
        ta.selectionStart = ta.selectionEnd = start + 4;
        syncHighlight();
      }
    });
    if (langSel) langSel.addEventListener("change", syncHighlight);
    syncHighlight();
  }

  // 5. Poll pending/judging rows on /submissions and /submissions/{id}
  const table = document.querySelector("[data-status-table]");
  if (table) {
    const poll = async () => {
      const pendingRows = Array.from(table.querySelectorAll("tr[data-pending]"));
      if (pendingRows.length === 0) return;
      const ids = pendingRows.map((r) => r.dataset.sid).join(",");
      try {
        const res = await fetch(`/submissions/poll?ids=${encodeURIComponent(ids)}`);
        if (!res.ok) return;
        const items = await res.json();
        let shouldReload = false;
        for (const item of items) {
          const row = table.querySelector(`tr[data-sid="${item.id}"]`);
          if (!row) continue;
          const resCell = row.querySelector(".col-result");
          if (resCell) {
            resCell.textContent = "";
            const span = document.createElement("span");
            const safeCls = /^[a-z0-9_-]+$/i.test(String(item.cls || "")) ? item.cls : "pending";
            span.className = `result result-${safeCls}`;
            span.textContent = String(item.label ?? "");
            resCell.appendChild(span);
          }
          const memCell = row.querySelector(".col-memory");
          if (memCell && item.memory_kb !== null) {
            memCell.textContent = "";
            memCell.append(document.createTextNode(`${item.memory_kb} `));
            const unit = document.createElement("span");
            unit.className = "unit";
            unit.textContent = "KB";
            memCell.appendChild(unit);
          }
          const timeCell = row.querySelector(".col-time");
          if (timeCell && item.time_ms !== null) {
            timeCell.textContent = "";
            timeCell.append(document.createTextNode(`${item.time_ms} `));
            const unit = document.createElement("span");
            unit.className = "unit";
            unit.textContent = "ms";
            timeCell.appendChild(unit);
          }
          if (item.done) {
            row.removeAttribute("data-pending");
            if (row.hasAttribute("data-reload")) shouldReload = true;
          }
        }
        if (shouldReload) {
          window.location.reload();
          return;
        }
      } catch {
        // retry on next tick
      }
      if (table.querySelector("tr[data-pending]")) {
        setTimeout(poll, 300);
      }
    };
    if (table.querySelector("tr[data-pending]")) {
      setTimeout(poll, 300);
    }
  }

  // 6. Toggle special judge validator section on admin problem form
  const spjToggles = document.querySelectorAll("[data-spj-toggle]");
  const spjBox = document.querySelector("[data-spj-box]");
  if (spjToggles.length && spjBox) {
    const syncSpj = () => {
      const checked = document.querySelector("[data-spj-toggle]:checked");
      spjBox.classList.toggle("hidden", !checked || checked.value !== "1");
    };
    spjToggles.forEach((el) => el.addEventListener("change", syncSpj));
    syncSpj();
  }

  // 6b. Sync "allow all languages" checkbox with individual language checkboxes
  const langAll = document.querySelector("[data-lang-all]");
  const langItems = Array.from(document.querySelectorAll("[data-lang-item]"));
  if (langAll && langItems.length) {
    langAll.addEventListener("change", () => {
      if (langAll.checked) {
        langItems.forEach((cb) => (cb.checked = false));
      } else if (!langItems.some((cb) => cb.checked)) {
        langAll.checked = true;
      }
    });
    langItems.forEach((cb) => {
      cb.addEventListener("change", () => {
        if (cb.checked) {
          langAll.checked = false;
        } else if (!langItems.some((el) => el.checked)) {
          langAll.checked = true;
        }
      });
    });
  }

  // 7. Confirm dialogs + double-submission guard on all POST / data-submit-once forms
  const lockForm = (form) => {
    form.dataset.submitting = "1";
    form
      .querySelectorAll("button[type='submit'], button:not([type]), input[type='submit']")
      .forEach((btn) => {
        if (btn.disabled) return;
        btn.disabled = true;
        btn.dataset.submitLocked = "1";
        if (btn.dataset.loadingText) {
          if (btn.dataset.originalText === undefined) {
            btn.dataset.originalText = btn.textContent;
          }
          btn.textContent = btn.dataset.loadingText;
        }
      });
  };

  const unlockForm = (form) => {
    delete form.dataset.submitting;
    form.querySelectorAll("[data-submit-locked='1']").forEach((btn) => {
      btn.disabled = false;
      delete btn.dataset.submitLocked;
      if (btn.dataset.originalText !== undefined) {
        btn.textContent = btn.dataset.originalText;
        delete btn.dataset.originalText;
      }
    });
  };

  document.addEventListener("submit", (e) => {
    const form = e.target;
    if (!(form instanceof HTMLFormElement)) return;
    if (form.dataset.submitting === "1") {
      e.preventDefault();
      return;
    }
    if (e.defaultPrevented) return;
    if (form.hasAttribute("data-confirm")) {
      const msg = form.dataset.confirm || "진행할까요?";
      if (!window.confirm(msg)) {
        e.preventDefault();
        return;
      }
    }
    const method = (form.getAttribute("method") || "get").toLowerCase();
    if (method === "post" || form.hasAttribute("data-submit-once")) {
      lockForm(form);
    }
  });

  window.addEventListener("pageshow", (e) => {
    if (e.persisted) {
      document.querySelectorAll("form[data-submitting='1']").forEach(unlockForm);
    }
  });

  // 8. PDF.js statement viewer (responsive multi-page canvas renderer with zoom & fallback)
  const pdfViewer = document.querySelector("[data-pdf-viewer]");
  if (pdfViewer) {
    const pdfUrl = pdfViewer.dataset.pdfUrl;
    const libCdnUrl = pdfViewer.dataset.pdfLib;
    const libIntegrity = pdfViewer.dataset.pdfLibIntegrity;
    const workerCdnUrl = pdfViewer.dataset.pdfWorker;
    const workerIntegrity = pdfViewer.dataset.pdfWorkerIntegrity;
    const pagesEl = pdfViewer.querySelector("[data-pdf-pages]");
    const statusEl = pdfViewer.querySelector("[data-pdf-status]");
    const fallbackEl = pdfViewer.querySelector("[data-pdf-fallback]");
    const infoEl = document.querySelector("[data-pdf-info]");
    const zoomLabelEl = document.querySelector("[data-pdf-zoom-label]");
    const zoomButtons = document.querySelectorAll("[data-pdf-zoom]");
    const fitButton = document.querySelector("[data-pdf-fit]");

    const showFallback = (reason) => {
      if (statusEl) statusEl.classList.add("hidden");
      if (pagesEl) pagesEl.innerHTML = "";
      if (fallbackEl) fallbackEl.classList.remove("hidden");
      if (infoEl) infoEl.textContent = reason || "기본 뷰어";
    };

    const fetchVerifiedBlobUrl = async (url, integrity) => {
      if (!url) return null;
      const opts = { mode: "cors", credentials: "omit" };
      if (integrity) opts.integrity = integrity;
      const res = await fetch(url, opts);
      if (!res.ok) return null;
      const code = await res.text();
      return URL.createObjectURL(new Blob([code], { type: "application/javascript" }));
    };

    const initPdfViewer = async () => {
      if (!pdfUrl || !libCdnUrl) {
        showFallback("기본 뷰어");
        return;
      }
      let libBlobUrl = null;
      let workerBlobUrl = null;
      let pdfjsLib = null;
      try {
        libBlobUrl = await fetchVerifiedBlobUrl(libCdnUrl, libIntegrity);
        if (!libBlobUrl) {
          showFallback("기본 뷰어");
          return;
        }
        pdfjsLib = await import(libBlobUrl);
      } catch {
        if (libBlobUrl) URL.revokeObjectURL(libBlobUrl);
        showFallback("기본 뷰어");
        return;
      }

      try {
        if (workerCdnUrl) {
          workerBlobUrl = await fetchVerifiedBlobUrl(workerCdnUrl, workerIntegrity);
          if (workerBlobUrl) {
            pdfjsLib.GlobalWorkerOptions.workerSrc = workerBlobUrl;
          }
        }
      } catch {
        // Worker fetch failed; fall back to browser's built-in viewer below
      }

      if (!workerBlobUrl) {
        if (libBlobUrl) URL.revokeObjectURL(libBlobUrl);
        showFallback("기본 뷰어");
        return;
      }

      let pdfDoc;
      try {
        const loadingTask = pdfjsLib.getDocument({
          url: pdfUrl,
          isEvalSupported: false,
          cMapUrl: "https://cdn.jsdelivr.net/npm/pdfjs-dist@6.5.438/cmaps/",
          cMapPacked: true,
        });
        pdfDoc = await loadingTask.promise;
      } catch {
        if (libBlobUrl) URL.revokeObjectURL(libBlobUrl);
        if (workerBlobUrl) URL.revokeObjectURL(workerBlobUrl);
        showFallback("기본 뷰어");
        return;
      }

      if (infoEl) infoEl.textContent = `총 ${pdfDoc.numPages}페이지`;
      let zoomFactor = 1.0; // 1.0 = fit container width
      let renderSeq = 0;

      const updateZoomLabel = () => {
        if (!zoomLabelEl) return;
        zoomLabelEl.textContent = Math.abs(zoomFactor - 1.0) < 0.01 ? "맞춤" : `${Math.round(zoomFactor * 100)}%`;
      };

      const renderAllPages = async () => {
        const mySeq = ++renderSeq;
        if (statusEl) {
          statusEl.textContent = `PDF 렌더링 중... (0 / ${pdfDoc.numPages})`;
          statusEl.classList.remove("hidden");
        }
        const availWidth = Math.max(280, (pdfViewer.clientWidth || 860) - 32);
        const dpr = Math.min(window.devicePixelRatio || 1, 2.5);
        const frag = document.createDocumentFragment();
        const tasks = [];

        for (let pageNum = 1; pageNum <= pdfDoc.numPages; pageNum++) {
          if (mySeq !== renderSeq) return;
          const page = await pdfDoc.getPage(pageNum);
          if (mySeq !== renderSeq) return;
          const baseVp = page.getViewport({ scale: 1.0 });
          const fitScale = availWidth / baseVp.width;
          const cssScale = Math.max(0.4, Math.min(fitScale * zoomFactor, 3.0));
          const cssVp = page.getViewport({ scale: cssScale });
          const renderVp = page.getViewport({ scale: cssScale * dpr });

          const wrap = document.createElement("div");
          wrap.className = "pdf-page-wrap";
          const canvas = document.createElement("canvas");
          canvas.className = "pdf-page-canvas";
          canvas.width = Math.floor(renderVp.width);
          canvas.height = Math.floor(renderVp.height);
          canvas.style.width = `${Math.floor(cssVp.width)}px`;
          canvas.style.height = `${Math.floor(cssVp.height)}px`;
          wrap.appendChild(canvas);
          frag.appendChild(wrap);
          tasks.push({ page, canvas, renderVp, pageNum });
        }

        if (mySeq !== renderSeq) return;
        pagesEl.innerHTML = "";
        pagesEl.appendChild(frag);

        for (const item of tasks) {
          if (mySeq !== renderSeq) return;
          const ctx = item.canvas.getContext("2d", { alpha: false });
          await item.page.render({ canvas: item.canvas, canvasContext: ctx, viewport: item.renderVp }).promise;
          if (statusEl && mySeq === renderSeq) {
            statusEl.textContent = `PDF 렌더링 중... (${item.pageNum} / ${pdfDoc.numPages})`;
          }
        }
        if (statusEl && mySeq === renderSeq) {
          statusEl.classList.add("hidden");
        }
      };

      zoomButtons.forEach((btn) => {
        btn.addEventListener("click", () => {
          const delta = parseFloat(btn.dataset.pdfZoom || "0");
          zoomFactor = Math.max(0.5, Math.min(2.5, Math.round((zoomFactor + delta) * 100) / 100));
          updateZoomLabel();
          renderAllPages();
        });
      });

      if (fitButton) {
        fitButton.addEventListener("click", () => {
          zoomFactor = 1.0;
          updateZoomLabel();
          renderAllPages();
        });
      }

      let resizeTimer = null;
      let lastWidth = pdfViewer.clientWidth;
      window.addEventListener("resize", () => {
        if (Math.abs(pdfViewer.clientWidth - lastWidth) < 24) return;
        lastWidth = pdfViewer.clientWidth;
        clearTimeout(resizeTimer);
        resizeTimer = setTimeout(() => renderAllPages(), 200);
      });

      updateZoomLabel();
      await renderAllPages();
    };

    initPdfViewer();
  }

  // 9. Bulk user restriction select-all, counter, and seconds input visibility
  const bulkCheckAll = document.querySelector("[data-bulk-check-all]");
  const bulkChecks = Array.from(document.querySelectorAll("[data-bulk-check]"));
  const bulkCount = document.querySelector("[data-bulk-count]");
  if (bulkChecks.length) {
    const syncBulk = () => {
      const checked = bulkChecks.filter((cb) => cb.checked).length;
      if (bulkCount) bulkCount.textContent = `${checked}명 선택됨`;
      if (bulkCheckAll) {
        bulkCheckAll.checked = checked > 0 && checked === bulkChecks.length;
        bulkCheckAll.indeterminate = checked > 0 && checked < bulkChecks.length;
      }
    };
    if (bulkCheckAll) {
      bulkCheckAll.addEventListener("change", () => {
        bulkChecks.forEach((cb) => (cb.checked = bulkCheckAll.checked));
        syncBulk();
      });
    }
    bulkChecks.forEach((cb) => cb.addEventListener("change", syncBulk));
    syncBulk();
  }

  const bulkActionSel = document.querySelector("[data-bulk-action]");
  const bulkSecondsWrap = document.querySelector("[data-bulk-seconds-wrap]");
  if (bulkActionSel && bulkSecondsWrap) {
    const syncBulkAction = () => {
      const needsSeconds = bulkActionSel.value === "temp_ban";
      bulkSecondsWrap.classList.toggle("hidden", !needsSeconds);
    };
    bulkActionSel.addEventListener("change", syncBulkAction);
    syncBulkAction();
  }

  // 10. Password visibility toggle button for all password inputs
  document.querySelectorAll("input[type='password']").forEach((input) => {
    if (input.dataset.pwToggleInit === "1") return;
    input.dataset.pwToggleInit = "1";
    const wrap = document.createElement("span");
    wrap.className = "pw-field";
    input.parentNode.insertBefore(wrap, input);
    wrap.appendChild(input);
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "pw-toggle";
    btn.textContent = "보기";
    btn.setAttribute("aria-label", "비밀번호 보기");
    btn.setAttribute("aria-pressed", "false");
    btn.addEventListener("click", () => {
      const show = input.type === "password";
      input.type = show ? "text" : "password";
      btn.textContent = show ? "숨기기" : "보기";
      btn.setAttribute("aria-label", show ? "비밀번호 숨기기" : "비밀번호 보기");
      btn.setAttribute("aria-pressed", show ? "true" : "false");
      input.focus();
    });
    wrap.appendChild(btn);
  });

  // Shared map of staged image placeholder key -> browser blob URL for live preview
  const stagedImageUrls = new Map();

  // 11. Staged statement image uploader with placeholders on admin problem form
  const imgUploader = document.querySelector("[data-img-uploader]");
  if (imgUploader) {
    const form = imgUploader.closest("form");
    const picker = imgUploader.querySelector("[data-img-picker]");
    const dropzone = imgUploader.querySelector("[data-img-dropzone]");
    const submitInput = imgUploader.querySelector("[data-img-submit-input]");
    const keysInput = imgUploader.querySelector("[data-img-keys]");
    const errorEl = imgUploader.querySelector("[data-img-error]");
    const stagedWrap = imgUploader.querySelector("[data-img-staged-wrap]");
    const stagedCountEl = imgUploader.querySelector("[data-img-staged-count]");
    const stagedListEl = imgUploader.querySelector("[data-img-staged-list]");
    const textareas = Array.from(document.querySelectorAll("[data-statement-textarea]"));

    const ALLOWED_EXTS = new Set([".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg"]);
    const MAX_BYTES = 20 * 1024 * 1024;
    const MAX_COUNT = 50;

    let activeTextarea = textareas[0] || null;
    let nextSeq = 1;
    /** @type {Array<{key: string, file: File, url: string}>} */
    const staged = [];

    textareas.forEach((ta) => {
      ta.addEventListener("focus", () => {
        activeTextarea = ta;
      });
    });

    const showError = (msg) => {
      if (!errorEl) return;
      if (!msg) {
        errorEl.textContent = "";
        errorEl.classList.add("hidden");
        return;
      }
      errorEl.textContent = msg;
      errorEl.classList.remove("hidden");
    };

    const formatSize = (bytes) => {
      if (bytes >= 1024 * 1024) return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
      return `${(bytes / 1024).toFixed(1)} KB`;
    };

    const safeAlt = (name) => String(name || "image").replace(/[\[\]\r\n]+/g, "").trim() || "image";

    const getExt = (name) => {
      const idx = String(name || "").lastIndexOf(".");
      return idx >= 0 ? name.slice(idx).toLowerCase() : "";
    };

    const insertAtCursor = (ta, snippet) => {
      const target = ta || activeTextarea || textareas[0];
      if (!target) return;
      const start = typeof target.selectionStart === "number" ? target.selectionStart : target.value.length;
      const end = typeof target.selectionEnd === "number" ? target.selectionEnd : target.value.length;
      target.value = target.value.slice(0, start) + snippet + target.value.slice(end);
      const pos = start + snippet.length;
      target.focus();
      target.setSelectionRange(pos, pos);
      target.dispatchEvent(new Event("input", { bubbles: true }));
    };

    const syncSubmitInputs = () => {
      stagedImageUrls.clear();
      staged.forEach((item) => {
        stagedImageUrls.set(item.key, item.url);
      });
      if (submitInput && typeof DataTransfer !== "undefined") {
        const dt = new DataTransfer();
        staged.forEach((item) => dt.items.add(item.file));
        submitInput.files = dt.files;
      }
      if (keysInput) {
        keysInput.value = JSON.stringify(staged.map((item) => item.key));
      }
    };

    const renderStaged = () => {
      if (!stagedListEl || !stagedWrap) return;
      stagedListEl.innerHTML = "";
      if (stagedCountEl) stagedCountEl.textContent = String(staged.length);
      stagedWrap.classList.toggle("hidden", staged.length === 0);

      staged.forEach((item) => {
        const placeholder = `{{image:${item.key}}}`;
        const mdSnippet = `![${safeAlt(item.file.name)}](${placeholder})`;

        const row = document.createElement("div");
        row.className = "img-asset-item img-asset-staged";

        const thumb = document.createElement("img");
        thumb.src = item.url;
        thumb.alt = item.file.name;
        thumb.className = "img-asset-thumb";
        row.appendChild(thumb);

        const meta = document.createElement("div");
        meta.className = "img-asset-meta";

        const nameLine = document.createElement("div");
        nameLine.className = "img-asset-name";
        const badge = document.createElement("span");
        badge.className = "img-badge-staged";
        badge.textContent = "예약됨";
        nameLine.appendChild(badge);
        nameLine.appendChild(document.createTextNode(` ${item.file.name} `));
        const sizeSpan = document.createElement("span");
        sizeSpan.className = "muted small";
        sizeSpan.textContent = `(${formatSize(item.file.size)})`;
        nameLine.appendChild(sizeSpan);
        meta.appendChild(nameLine);

        const phLine = document.createElement("div");
        phLine.className = "img-asset-placeholder";
        const code = document.createElement("code");
        code.textContent = placeholder;
        phLine.appendChild(code);
        meta.appendChild(phLine);
        row.appendChild(meta);

        const actions = document.createElement("div");
        actions.className = "img-asset-actions";

        const insertBtn = document.createElement("button");
        insertBtn.type = "button";
        insertBtn.className = "btn small";
        insertBtn.textContent = "지문에 삽입";
        insertBtn.addEventListener("click", () => {
          insertAtCursor(activeTextarea, mdSnippet);
        });
        actions.appendChild(insertBtn);

        const copyBtn = document.createElement("button");
        copyBtn.type = "button";
        copyBtn.className = "btn small";
        copyBtn.textContent = "복사";
        copyBtn.addEventListener("click", async () => {
          try {
            await navigator.clipboard.writeText(mdSnippet);
            const orig = copyBtn.textContent;
            copyBtn.textContent = "복사됨";
            setTimeout(() => (copyBtn.textContent = orig), 1200);
          } catch {
            // Clipboard API may be unavailable on non-HTTPS origins
          }
        });
        actions.appendChild(copyBtn);

        const removeBtn = document.createElement("button");
        removeBtn.type = "button";
        removeBtn.className = "btn small";
        removeBtn.textContent = "예약 취소";
        removeBtn.addEventListener("click", () => {
          const idx = staged.findIndex((s) => s.key === item.key);
          if (idx >= 0) {
            URL.revokeObjectURL(staged[idx].url);
            staged.splice(idx, 1);
            syncSubmitInputs();
            renderStaged();
          }
        });
        actions.appendChild(removeBtn);

        row.appendChild(actions);
        stagedListEl.appendChild(row);
      });
    };

    const addFiles = (fileList, autoInsertTarget = null) => {
      showError("");
      const errors = [];
      const added = [];
      for (const rawFile of Array.from(fileList || [])) {
        if (staged.length >= MAX_COUNT) {
          errors.push(`이미지는 한 번에 최대 ${MAX_COUNT}개까지 예약할 수 있습니다.`);
          break;
        }
        let file = rawFile;
        let ext = getExt(file.name);
        if (!ext && file.type && file.type.startsWith("image/")) {
          const mimeMap = {
            "image/png": ".png",
            "image/jpeg": ".jpg",
            "image/gif": ".gif",
            "image/webp": ".webp",
            "image/svg+xml": ".svg",
          };
          const inferred = mimeMap[file.type.toLowerCase()];
          if (inferred) {
            ext = inferred;
            file = new File([file], `pasted_${nextSeq}${inferred}`, { type: file.type });
          }
        }
        if (!ALLOWED_EXTS.has(ext)) {
          errors.push(`지원하지 않는 형식입니다: ${file.name || "(이름 없음)"}`);
          continue;
        }
        if (file.size <= 0) {
          errors.push(`비어 있는 파일입니다: ${file.name}`);
          continue;
        }
        if (file.size > MAX_BYTES) {
          errors.push(`파일 크기가 20MB를 초과합니다: ${file.name}`);
          continue;
        }
        const key = String(nextSeq++);
        const entry = { key, file, url: URL.createObjectURL(file) };
        staged.push(entry);
        added.push(entry);
      }
      if (errors.length) {
        showError(errors.join(" / "));
      }
      if (added.length) {
        syncSubmitInputs();
        renderStaged();
        if (autoInsertTarget) {
          const snippets = added
            .map((entry) => `![${safeAlt(entry.file.name)}]({{image:${entry.key}}})`)
            .join("\n");
          insertAtCursor(autoInsertTarget, snippets);
        }
      }
    };

    if (picker) {
      picker.addEventListener("change", () => {
        if (picker.files && picker.files.length) {
          addFiles(picker.files);
          picker.value = "";
        }
      });
    }

    if (dropzone) {
      dropzone.addEventListener("dragover", (e) => {
        e.preventDefault();
        dropzone.classList.add("is-dragover");
      });
      dropzone.addEventListener("dragleave", () => {
        dropzone.classList.remove("is-dragover");
      });
      dropzone.addEventListener("drop", (e) => {
        e.preventDefault();
        dropzone.classList.remove("is-dragover");
        if (e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files.length) {
          addFiles(e.dataTransfer.files);
        }
      });
    }

    // Paste images directly into any statement textarea to stage & insert placeholder
    textareas.forEach((ta) => {
      ta.addEventListener("paste", (e) => {
        const items = e.clipboardData && e.clipboardData.items ? Array.from(e.clipboardData.items) : [];
        const imgFiles = items
          .filter((it) => it.kind === "file" && it.type.startsWith("image/"))
          .map((it) => it.getAsFile())
          .filter(Boolean);
        if (!imgFiles.length) return;
        e.preventDefault();
        activeTextarea = ta;
        addFiles(imgFiles, ta);
      });
    });

    // Insert existing problem images into the active statement textarea
    imgUploader.querySelectorAll("[data-img-insert-md]").forEach((btn) => {
      btn.addEventListener("click", () => {
        insertAtCursor(activeTextarea, btn.dataset.imgInsertMd || "");
      });
    });

    if (form) {
      form.addEventListener("submit", () => {
        syncSubmitInputs();
      });
    }

    window.addEventListener("beforeunload", () => {
      staged.forEach((item) => URL.revokeObjectURL(item.url));
    });
  }

  // 12. Markdown preview tabs on admin problem form
  const mdFields = Array.from(document.querySelectorAll("[data-md-field]"));
  if (mdFields.length) {
    const getCsrfToken = () => {
      const input = document.querySelector("input[name='csrf_token']");
      return input ? input.value : "";
    };

    const resolveStagedImages = (container) => {
      const re = /^\{\{image:([^{}\s]+)\}\}$/;
      container.querySelectorAll("img").forEach((img) => {
        const rawSrc = img.getAttribute("src") || "";
        let decoded = rawSrc;
        try {
          decoded = decodeURIComponent(rawSrc);
        } catch {
          decoded = rawSrc;
        }
        const m = decoded.match(re);
        if (!m) return;
        const url = stagedImageUrls.get(m[1]);
        if (url) {
          img.setAttribute("src", url);
          img.dataset.stagedPreview = "1";
          if (!img.getAttribute("title")) {
            img.setAttribute("title", `업로드 예약된 이미지 ({{image:${m[1]}}})`);
          }
        }
      });
    };

    const renderRichContent = (container) => {
      if (typeof renderMathInElement === "function") {
        renderMathInElement(container, {
          delimiters: [
            { left: "$$", right: "$$", display: true },
            { left: "\\[", right: "\\]", display: true },
            { left: "$", right: "$", display: false },
            { left: "\\(", right: "\\)", display: false },
          ],
          throwOnError: false,
        });
      }
      if (typeof hljs !== "undefined") {
        container.querySelectorAll("pre code").forEach((el) => {
          hljs.highlightElement(el);
        });
      }
    };

    mdFields.forEach((field) => {
      const writeTab = field.querySelector("[data-md-tab='write']");
      const previewTab = field.querySelector("[data-md-tab='preview']");
      const textarea = field.querySelector("[data-md-input]");
      const previewBox = field.querySelector("[data-md-preview]");
      const previewBody = field.querySelector("[data-md-preview-body]");
      if (!writeTab || !previewTab || !textarea || !previewBox || !previewBody) return;

      let reqSeq = 0;

      const setMode = (mode) => {
        const isPreview = mode === "preview";
        writeTab.classList.toggle("is-active", !isPreview);
        writeTab.setAttribute("aria-selected", String(!isPreview));
        previewTab.classList.toggle("is-active", isPreview);
        previewTab.setAttribute("aria-selected", String(isPreview));
        textarea.classList.toggle("hidden", isPreview);
        previewBox.classList.toggle("hidden", !isPreview);
      };

      writeTab.addEventListener("click", () => {
        reqSeq++;
        setMode("write");
        textarea.focus();
      });

      previewTab.addEventListener("click", async () => {
        setMode("preview");
        const mySeq = ++reqSeq;
        const text = textarea.value || "";
        if (!text.trim()) {
          previewBody.innerHTML = '<p class="muted small">미리볼 내용이 없습니다.</p>';
          return;
        }
        previewBody.innerHTML = '<p class="muted small">미리보기 불러오는 중...</p>';
        try {
          const res = await fetch("/admin/markdown-preview", {
            method: "POST",
            headers: {
              "Content-Type": "application/json",
              "X-CSRF-Token": getCsrfToken(),
            },
            body: JSON.stringify({ text }),
          });
          if (mySeq !== reqSeq) return;
          if (!res.ok) {
            previewBody.innerHTML = '<p class="muted small">미리보기를 불러오지 못했습니다.</p>';
            return;
          }
          const data = await res.json();
          if (mySeq !== reqSeq) return;
          previewBody.innerHTML = data.html || '<p class="muted small">미리볼 내용이 없습니다.</p>';
          resolveStagedImages(previewBody);
          renderRichContent(previewBody);
        } catch {
          if (mySeq !== reqSeq) return;
          previewBody.innerHTML = '<p class="muted small">미리보기 요청 중 오류가 발생했습니다.</p>';
        }
      });
    });
  }

  // 13. Real-time server clock in footer
  const clockEl = document.querySelector("[data-server-clock]");
  if (clockEl) {
    const initialEpochMs = Number(clockEl.dataset.serverEpochMs);
    const tz = (clockEl.dataset.serverTz || "").trim();
    if (Number.isFinite(initialEpochMs) && initialEpochMs > 0) {
      const startPerf = typeof performance !== "undefined" ? performance.now() : null;
      const startWall = Date.now();

      let formatter = null;
      try {
        const opts = {
          year: "numeric",
          month: "2-digit",
          day: "2-digit",
          hour: "2-digit",
          minute: "2-digit",
          second: "2-digit",
          hour12: false,
        };
        if (tz) opts.timeZone = tz;
        formatter = new Intl.DateTimeFormat("en-CA", opts);
      } catch {
        formatter = null;
      }

      const formatServerTime = (ms) => {
        const dt = new Date(ms);
        if (formatter) {
          const parts = {};
          formatter.formatToParts(dt).forEach((p) => {
            parts[p.type] = p.value;
          });
          if (parts.year && parts.month && parts.day && parts.hour && parts.minute && parts.second) {
            const hh = parts.hour === "24" ? "00" : parts.hour;
            return `${parts.year}-${parts.month}-${parts.day} ${hh}:${parts.minute}:${parts.second}`;
          }
        }
        const pad = (n) => String(n).padStart(2, "0");
        return `${dt.getFullYear()}-${pad(dt.getMonth() + 1)}-${pad(dt.getDate())} ${pad(dt.getHours())}:${pad(dt.getMinutes())}:${pad(dt.getSeconds())}`;
      };

      const tick = () => {
        const elapsed = startPerf !== null ? performance.now() - startPerf : Date.now() - startWall;
        const nowMs = initialEpochMs + elapsed;
        clockEl.textContent = formatServerTime(nowMs);
        const delay = 1000 - (Math.floor(nowMs) % 1000) + 15;
        setTimeout(tick, Math.max(100, delay));
      };
      tick();
    }
  }

  // Immediate account withdrawal confirmation modal on /settings/profile
  const withdrawModal = document.querySelector("[data-withdraw-modal]");
  if (withdrawModal) {
    const openBtns = document.querySelectorAll("[data-withdraw-open]");
    const closeBtns = withdrawModal.querySelectorAll("[data-withdraw-close]");
    const openModal = () => {
      withdrawModal.classList.remove("hidden");
      document.body.classList.add("privacy-locked");
      const firstBtn = withdrawModal.querySelector("[data-withdraw-close]");
      if (firstBtn) firstBtn.focus();
    };
    const closeModal = () => {
      withdrawModal.classList.add("hidden");
      document.body.classList.remove("privacy-locked");
    };
    openBtns.forEach((btn) => btn.addEventListener("click", openModal));
    closeBtns.forEach((btn) => btn.addEventListener("click", closeModal));
    withdrawModal.addEventListener("click", (e) => {
      if (e.target === withdrawModal) closeModal();
    });
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape" && !withdrawModal.classList.contains("hidden")) {
        closeModal();
      }
    });
  }
});
