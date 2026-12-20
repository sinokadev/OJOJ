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

  // 7. Prevent accidental double-submission on large upload forms
  document.querySelectorAll("form[data-submit-once]").forEach((form) => {
    form.addEventListener("submit", (e) => {
      if (form.dataset.submitting === "1") {
        e.preventDefault();
        return;
      }
      form.dataset.submitting = "1";
      form.querySelectorAll("button[type='submit'], button:not([type])").forEach((btn) => {
        btn.disabled = true;
        if (btn.dataset.loadingText) {
          btn.textContent = btn.dataset.loadingText;
        }
      });
    });
  });
});
