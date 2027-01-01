(() => {
  const studio = document.getElementById("studio");
  if (!studio) return;

  const toastEl = document.getElementById("toast");
  let toastTimer = null;
  const toast = (msg, type = "info") => {
    toastEl.textContent = msg;
    toastEl.className = `toast ${type}`;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => toastEl.classList.add("hidden"), 2800);
  };

  const KNOWN_LANGS = (() => {
    try {
      return new Set(Object.keys(JSON.parse(studio.dataset.languages || "{}")));
    } catch {
      return new Set();
    }
  })();

  const safeName = (s, fallback = "file") => {
    const base = String(s || "").replace(/\\/g, "/").split("/").pop() || "";
    const cleaned = base.replace(/[^A-Za-z0-9._-]+/g, "_").replace(/^[._]+|[._]+$/g, "");
    return cleaned || fallback;
  };
  const safeLabel = (s, fallback = "A") => {
    const cleaned = String(s || "").trim().replace(/[^A-Za-z0-9_-]+/g, "").slice(0, 24);
    return cleaned || fallback;
  };
  const escapeHtml = (s) =>
    String(s || "").replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");

  const bufToBase64 = (buf) => {
    const bytes = new Uint8Array(buf);
    let bin = "";
    const step = 0x8000;
    for (let i = 0; i < bytes.length; i += step) {
      bin += String.fromCharCode(...bytes.subarray(i, i + step));
    }
    return btoa(bin);
  };

  const base64ToBytes = (b64) => {
    const bin = atob(String(b64 || ""));
    const bytes = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
    return bytes;
  };

  // --- Minimal YAML dump & parse (100% client-side) ---
  const yScalar = (v) => {
    if (typeof v === "boolean") return v ? "true" : "false";
    if (typeof v === "number") return String(v);
    return JSON.stringify(String(v ?? ""));
  };

  const dumpYaml = (obj, indent = 0) => {
    const pad = " ".repeat(indent);
    const lines = [];
    for (const [k, v] of Object.entries(obj)) {
      if (v && typeof v === "object" && !Array.isArray(v)) {
        const entries = Object.entries(v);
        if (!entries.length) {
          lines.push(`${pad}${k}: {}`);
        } else {
          lines.push(`${pad}${k}:`);
          lines.push(dumpYaml(v, indent + 2));
        }
      } else if (Array.isArray(v)) {
        if (!v.length) {
          lines.push(`${pad}${k}: []`);
        } else {
          lines.push(`${pad}${k}:`);
          for (const item of v) {
            if (item && typeof item === "object" && !Array.isArray(item)) {
              const entries = Object.entries(item);
              entries.forEach(([ik, iv], idx) => {
                lines.push(`${pad}  ${idx === 0 ? "- " : "  "}${ik}: ${yScalar(iv)}`);
              });
            } else {
              lines.push(`${pad}  - ${yScalar(item)}`);
            }
          }
        }
      } else {
        lines.push(`${pad}${k}: ${yScalar(v)}`);
      }
    }
    return lines.join("\n");
  };

  const unquote = (s) => {
    const t = String(s || "").trim();
    if (t.length >= 2 && ((t[0] === '"' && t[t.length - 1] === '"') || (t[0] === "'" && t[t.length - 1] === "'"))) {
      if (t[0] === '"') {
        try { return JSON.parse(t); } catch { return t.slice(1, -1); }
      }
      return t.slice(1, -1).replace(/''/g, "'");
    }
    return t;
  };

  const parseScalar = (s) => {
    const t = String(s || "").trim();
    if (t === "true" || t === "True") return true;
    if (t === "false" || t === "False") return false;
    if (t === "[]") return [];
    if (t === "{}") return {};
    if (t.startsWith("[") && t.endsWith("]")) {
      const inner = t.slice(1, -1).trim();
      if (!inner) return [];
      return inner.split(",").map((p) => unquote(p.trim())).filter(Boolean);
    }
    if (/^-?\d+(\.\d+)?$/.test(t)) return Number(t);
    return unquote(t);
  };

  const parseYaml = (text) => {
    const lines = String(text || "").replace(/\r\n/g, "\n").split("\n");
    const out = {};
    let curKey = null;
    for (const raw of lines) {
      const trimmed = raw.trim();
      if (!trimmed || trimmed.startsWith("#") || trimmed === "---" || trimmed === "...") continue;
      const indent = raw.search(/\S/);
      if (indent > 0 && curKey !== null) {
        if (trimmed.startsWith("- ")) {
          if (!Array.isArray(out[curKey])) out[curKey] = [];
          out[curKey].push(parseScalar(trimmed.slice(2)));
        } else {
          const idx = trimmed.indexOf(":");
          if (idx > 0) {
            if (!out[curKey] || typeof out[curKey] !== "object" || Array.isArray(out[curKey])) {
              out[curKey] = {};
            }
            const sk = unquote(trimmed.slice(0, idx));
            const sv = trimmed.slice(idx + 1).trim();
            out[curKey][sk] = parseScalar(sv);
          }
        }
        continue;
      }
      const idx = trimmed.indexOf(":");
      if (idx <= 0) continue;
      const k = unquote(trimmed.slice(0, idx));
      const v = trimmed.slice(idx + 1).trim();
      curKey = k;
      out[k] = v === "" ? {} : parseScalar(v);
    }
    return out;
  };

  const parseIni = (text) => {
    const out = {};
    for (const raw of String(text || "").replace(/\r\n/g, "\n").split("\n")) {
      const line = raw.trim();
      if (!line || line.startsWith("#") || line.startsWith(";")) continue;
      const eq = line.indexOf("=");
      if (eq < 0) continue;
      out[line.slice(0, eq).trim().toLowerCase()] = unquote(line.slice(eq + 1).trim());
    }
    return out;
  };

  // --- State ---
  const makeProblem = (label = "A") => ({
    label,
    title: "",
    authors: [],
    source_group: "",
    source_text: "",
    allowed_languages: [],
    visibility: "public",
    judge_status: "ready",
    category: "official",
    no_extra_time: false,
    timelimit: 1.0,
    memory_limit: 256,
    validation: "default",
    statement_mode: "markdown",
    sections: { description: "", input: "", output: "", hint: "", note: "" },
    pdf: null,
    testcases: { sample: [], secret: [] },
    input_validators: [],
    output_validators: [],
    submissions_accepted: [],
    submissions_wrong_answer: [],
  });

  const state = {
    mode: "single",
    contest: { name: "", short_name: "", duration: "", start_time: "" },
    problems: [makeProblem("A")],
    activeIndex: 0,
    activeSection: "description",
  };

  const cur = () => state.problems[state.activeIndex] || state.problems[0];

  // --- Markdown + KaTeX preview (100% client-side) ---
  const secEditor = document.getElementById("sec-editor");
  const secPreview = document.getElementById("sec-preview");

  const protectMath = (src) => {
    const store = [];
    const text = String(src || "").replace(
      /(\$\$[\s\S]*?\$\$|\\\[[\s\S]*?\\\]|\$(?!\s)(?:\\.|[^$\\\n])+?(?<!\s)\$|\\\([\s\S]*?\\\))/g,
      (m) => {
        const id = store.length;
        store.push(m);
        return `@@MATH_${id}@@`;
      }
    );
    return { text, store };
  };

  const renderPreview = () => {
    const raw = secEditor.value || "";
    if (!raw.trim()) {
      secPreview.innerHTML = '<p class="muted small">미리볼 내용이 없습니다.</p>';
      return;
    }
    const { text, store } = protectMath(raw);
    let html = "";
    if (typeof marked !== "undefined" && typeof marked.parse === "function") {
      html = marked.parse(text, { breaks: true, gfm: true });
    } else {
      html = `<p>${escapeHtml(text).replace(/\n/g, "<br>")}</p>`;
    }
    html = html.replace(/@@MATH_(\d+)@@/g, (_, i) => escapeHtml(store[Number(i)] || ""));
    secPreview.innerHTML = html;

    if (typeof renderMathInElement === "function") {
      renderMathInElement(secPreview, {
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
      secPreview.querySelectorAll("pre code").forEach((el) => hljs.highlightElement(el));
    }
  };

  // --- Package Tree Preview ---
  const buildTree = () => {
    const p = cur();
    const lines = [];
    const renderProbTree = (prob, prefix = "") => {
      lines.push(`${prefix}problem.yaml`);
      lines.push(`${prefix}domjudge-problem.ini`);
      lines.push(`${prefix}oj.yaml`);
      lines.push(`${prefix}problem_statement/`);
      if (prob.statement_mode === "pdf") {
        lines.push(`${prefix}  problem.pdf`);
        if ((prob.sections.note || "").trim()) lines.push(`${prefix}  note.md`);
      } else {
        ["description", "input", "output", "hint", "note"].forEach((s) => {
          if ((prob.sections[s] || "").trim()) lines.push(`${prefix}  ${s}.md`);
        });
      }
      if (prob.testcases.sample.length) lines.push(`${prefix}data/sample/ (${prob.testcases.sample.length})`);
      if (prob.testcases.secret.length) lines.push(`${prefix}data/secret/ (${prob.testcases.secret.length})`);
      if (prob.input_validators.length) lines.push(`${prefix}input_validators/ (${prob.input_validators.length})`);
      if (prob.output_validators.length) lines.push(`${prefix}output_validators/ (${prob.output_validators.length})`);
      if (prob.submissions_accepted.length) lines.push(`${prefix}submissions/accepted/ (${prob.submissions_accepted.length})`);
      if (prob.submissions_wrong_answer.length) lines.push(`${prefix}submissions/wrong_answer/ (${prob.submissions_wrong_answer.length})`);
    };

    if (state.mode === "contest") {
      lines.push(`${safeName(state.contest.short_name || state.contest.name || "contest", "contest")}.zip`);
      lines.push("├── contest.yaml");
      lines.push("├── problems.yaml");
      lines.push(`└── problems/ (${state.problems.length})`);
      renderProbTree(p, `    ${safeLabel(p.label)}/`);
    } else {
      lines.push(`${safeName(p.title || "problem", "problem")}.zip`);
      renderProbTree(p, "  ");
    }
    document.getElementById("tree-preview").textContent = lines.join("\n");
  };

  // --- Render UI ---
  const renderSidebar = () => {
    const isContest = state.mode === "contest";
    document.getElementById("contest-sidebar").classList.toggle("hidden", !isContest);
    document.getElementById("p-label-wrap").classList.toggle("hidden", !isContest);
    document.getElementById("ws-label-chip").classList.toggle("hidden", !isContest);
    document.querySelectorAll("[data-mode-btn]").forEach((b) => b.classList.toggle("active", b.dataset.modeBtn === state.mode));

    document.getElementById("c-name").value = state.contest.name || "";
    document.getElementById("c-short-name").value = state.contest.short_name || "";
    document.getElementById("c-duration").value = state.contest.duration || "";
    document.getElementById("c-start-time").value = state.contest.start_time || "";

    const probList = document.getElementById("prob-list");
    probList.innerHTML = "";
    state.problems.forEach((p, idx) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = `prob-item ${idx === state.activeIndex ? "active" : ""}`;
      btn.innerHTML = `
        <span class="prob-label">${escapeHtml(p.label || `P${idx + 1}`)}</span>
        <span class="prob-name">${escapeHtml(p.title || "제목 없음")}</span>
        ${p.category === "unofficial" ? '<span class="prob-cat">번외</span>' : ""}
      `;
      btn.addEventListener("click", () => {
        state.activeIndex = idx;
        renderAll();
      });
      probList.appendChild(btn);
    });

    const p = cur();
    document.getElementById("ws-label-chip").textContent = p.label || "A";
    document.getElementById("ws-title").textContent = p.title || "새 문제";
    document.getElementById("ws-sub").textContent =
      state.mode === "contest"
        ? `대회 패키지 · ${state.contest.name || "Untitled Contest"} · ${p.category === "unofficial" ? "번외" : "공식"}`
        : "단일 문제 패키지 · DOMjudge / ICPC 호환 + oj.yaml";
    document.getElementById("nav-stmt-mode").textContent = p.statement_mode === "pdf" ? "PDF" : "MD";
    document.getElementById("nav-tc-count").textContent = `${p.testcases.sample.length}/${p.testcases.secret.length}`;
    document.getElementById("nav-file-count").textContent = String(
      p.input_validators.length +
      p.output_validators.length +
      p.submissions_accepted.length +
      p.submissions_wrong_answer.length
    );
    buildTree();
  };

  const renderMeta = () => {
    const p = cur();
    document.getElementById("p-title").value = p.title || "";
    document.getElementById("p-authors").value = (p.authors || []).join(", ");
    document.getElementById("p-label").value = p.label || "";
    document.getElementById("p-category").value = p.category || "official";
    document.getElementById("p-visibility").value = p.visibility || "public";
    document.getElementById("p-judge-status").value = p.judge_status || "ready";
    document.getElementById("p-source-group").value = p.source_group || "";
    document.getElementById("p-source-text").value = p.source_text || "";
    document.getElementById("p-timelimit").value = p.timelimit ?? 1.0;
    document.getElementById("p-memory").value = p.memory_limit ?? 256;
    document.getElementById("p-validation").value = p.validation || "default";
    document.getElementById("p-no-extra-time").checked = Boolean(p.no_extra_time);
    const selected = new Set(p.allowed_languages || []);
    document.querySelectorAll("[data-lang-cb]").forEach((cb) => (cb.checked = selected.has(cb.value)));
  };

  const renderStatement = () => {
    const p = cur();
    const isPdf = p.statement_mode === "pdf";
    document.querySelectorAll("[data-stmt-btn]").forEach((b) => b.classList.toggle("active", b.dataset.stmtBtn === p.statement_mode));
    document.getElementById("sec-tabs").classList.toggle("hidden", isPdf);
    document.getElementById("stmt-md-wrap").classList.toggle("hidden", isPdf);
    document.getElementById("stmt-pdf-wrap").classList.toggle("hidden", !isPdf);

    document.querySelectorAll("[data-sec-btn]").forEach((b) => b.classList.toggle("active", b.dataset.secBtn === state.activeSection));
    document.getElementById("editor-file-label").textContent = `problem_statement/${state.activeSection}.md`;
    secEditor.value = p.sections[state.activeSection] || "";
    renderPreview();

    const pdfName = document.getElementById("pdf-name");
    const pdfClear = document.getElementById("pdf-clear");
    if (p.pdf && p.pdf.content) {
      pdfName.textContent = `${p.pdf.name || "problem.pdf"} (첨부됨)`;
      pdfClear.classList.remove("hidden");
    } else {
      pdfName.textContent = "선택된 PDF 파일이 없습니다.";
      pdfClear.classList.add("hidden");
    }
    document.getElementById("pdf-note").value = p.sections.note || "";
  };

  const renderTestcases = (group) => {
    const p = cur();
    const container = document.getElementById(`tc-list-${group}`);
    container.innerHTML = "";
    const list = p.testcases[group] || [];
    if (!list.length) {
      container.innerHTML = '<div class="muted small">등록된 테스트케이스가 없습니다.</div>';
      return;
    }
    list.forEach((tc, idx) => {
      const card = document.createElement("div");
      card.className = "tc-card";
      card.innerHTML = `
        <div class="tc-head">
          <input class="input tc-name" type="text" value="${escapeHtml(tc.name)}" placeholder="이름 (예: 1)">
          <div class="actions">
            ${tc.in_is_base64 ? '<span class="tag">Base64 .in</span>' : ""}
            ${tc.ans_is_base64 ? '<span class="tag">Base64 .ans</span>' : ""}
            <button type="button" class="mini-btn danger">삭제</button>
          </div>
        </div>
        <div class="grid-2" style="margin:0">
          <label class="field"><span>입력 (.in)</span><textarea class="tc-area tc-in" ${tc.in_is_base64 ? "readonly" : ""}>${escapeHtml(tc.in_content)}</textarea></label>
          <label class="field"><span>출력 (.ans)</span><textarea class="tc-area tc-ans" ${tc.ans_is_base64 ? "readonly" : ""}>${escapeHtml(tc.ans_content)}</textarea></label>
        </div>
      `;
      card.querySelector(".tc-name").addEventListener("input", (e) => (tc.name = e.target.value));
      card.querySelector(".tc-in").addEventListener("input", (e) => (tc.in_content = e.target.value));
      card.querySelector(".tc-ans").addEventListener("input", (e) => (tc.ans_content = e.target.value));
      card.querySelector(".danger").addEventListener("click", () => {
        p.testcases[group].splice(idx, 1);
        renderTestcases(group);
        renderSidebar();
      });
      container.appendChild(card);
    });
  };

  const renderBuckets = () => {
    const p = cur();
    ["input_validators", "output_validators", "submissions_accepted", "submissions_wrong_answer"].forEach((key) => {
      const el = document.getElementById(`bucket-${key}`);
      el.innerHTML = "";
      const items = p[key] || [];
      if (!items.length) {
        el.innerHTML = '<div class="muted small">등록된 파일이 없습니다.</div>';
        return;
      }
      items.forEach((f, idx) => {
        const row = document.createElement("div");
        row.className = "file-row";
        row.innerHTML = `<span>${escapeHtml(f.name)} ${f.is_base64 ? '<span class="tag">bin</span>' : ""}</span><button type="button" class="mini-btn danger">삭제</button>`;
        row.querySelector("button").addEventListener("click", () => {
          p[key].splice(idx, 1);
          renderBuckets();
          renderSidebar();
        });
        el.appendChild(row);
      });
    });
  };

  const renderAll = () => {
    renderSidebar();
    renderMeta();
    renderStatement();
    renderTestcases("sample");
    renderTestcases("secret");
    renderBuckets();
  };

  // --- Wire Events ---
  document.querySelectorAll("[data-mode-btn]").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.mode = btn.dataset.modeBtn;
      renderSidebar();
    });
  });

  document.querySelectorAll("[data-tab-btn]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const target = btn.dataset.tabBtn;
      document.querySelectorAll("[data-tab-btn]").forEach((b) => b.classList.toggle("active", b === btn));
      document.querySelectorAll("[data-tab-panel]").forEach((p) => p.classList.toggle("hidden", p.dataset.tabPanel !== target));
    });
  });

  document.getElementById("c-name").addEventListener("input", (e) => { state.contest.name = e.target.value; renderSidebar(); });
  document.getElementById("c-short-name").addEventListener("input", (e) => { state.contest.short_name = e.target.value; buildTree(); });
  document.getElementById("c-duration").addEventListener("input", (e) => (state.contest.duration = e.target.value));
  document.getElementById("c-start-time").addEventListener("input", (e) => (state.contest.start_time = e.target.value));

  document.getElementById("prob-add").addEventListener("click", () => {
    const n = state.problems.length + 1;
    state.problems.push(makeProblem(n <= 26 ? String.fromCharCode(64 + n) : `P${n}`));
    state.activeIndex = state.problems.length - 1;
    renderAll();
  });
  document.getElementById("prob-dup").addEventListener("click", () => {
    const copy = JSON.parse(JSON.stringify(cur()));
    copy.label = `${copy.label || "P"}_COPY`;
    state.problems.splice(state.activeIndex + 1, 0, copy);
    state.activeIndex += 1;
    renderAll();
  });
  document.getElementById("prob-up").addEventListener("click", () => {
    if (state.activeIndex <= 0) return;
    const i = state.activeIndex;
    [state.problems[i - 1], state.problems[i]] = [state.problems[i], state.problems[i - 1]];
    state.activeIndex -= 1;
    renderSidebar();
  });
  document.getElementById("prob-down").addEventListener("click", () => {
    if (state.activeIndex >= state.problems.length - 1) return;
    const i = state.activeIndex;
    [state.problems[i], state.problems[i + 1]] = [state.problems[i + 1], state.problems[i]];
    state.activeIndex += 1;
    renderSidebar();
  });
  document.getElementById("prob-del").addEventListener("click", () => {
    if (state.problems.length <= 1) return toast("최소 1개 이상의 문제가 필요합니다.", "error");
    state.problems.splice(state.activeIndex, 1);
    state.activeIndex = Math.max(0, state.activeIndex - 1);
    renderAll();
  });

  document.getElementById("p-title").addEventListener("input", (e) => { cur().title = e.target.value; renderSidebar(); });
  document.getElementById("p-authors").addEventListener("input", (e) => { cur().authors = e.target.value.split(",").map((s) => s.trim()).filter(Boolean); });
  document.getElementById("p-label").addEventListener("input", (e) => { cur().label = e.target.value; renderSidebar(); });
  document.getElementById("p-category").addEventListener("change", (e) => { cur().category = e.target.value; renderSidebar(); });
  document.getElementById("p-visibility").addEventListener("change", (e) => (cur().visibility = e.target.value));
  document.getElementById("p-judge-status").addEventListener("change", (e) => (cur().judge_status = e.target.value));
  document.getElementById("p-source-group").addEventListener("input", (e) => (cur().source_group = e.target.value));
  document.getElementById("p-source-text").addEventListener("input", (e) => (cur().source_text = e.target.value));
  document.getElementById("p-timelimit").addEventListener("input", (e) => (cur().timelimit = parseFloat(e.target.value) || 1.0));
  document.getElementById("p-memory").addEventListener("input", (e) => (cur().memory_limit = parseInt(e.target.value, 10) || 256));
  document.getElementById("p-validation").addEventListener("change", (e) => (cur().validation = e.target.value));
  document.getElementById("p-no-extra-time").addEventListener("change", (e) => (cur().no_extra_time = e.target.checked));
  document.querySelectorAll("[data-lang-cb]").forEach((cb) => {
    cb.addEventListener("change", () => {
      cur().allowed_languages = Array.from(document.querySelectorAll("[data-lang-cb]:checked")).map((x) => x.value);
    });
  });

  document.querySelectorAll("[data-stmt-btn]").forEach((btn) => {
    btn.addEventListener("click", () => {
      cur().statement_mode = btn.dataset.stmtBtn;
      renderStatement();
      renderSidebar();
    });
  });
  document.querySelectorAll("[data-sec-btn]").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.activeSection = btn.dataset.secBtn;
      renderStatement();
    });
  });
  secEditor.addEventListener("input", () => {
    cur().sections[state.activeSection] = secEditor.value;
    renderPreview();
    buildTree();
  });
  document.getElementById("pdf-note").addEventListener("input", (e) => {
    cur().sections.note = e.target.value;
    buildTree();
  });
  document.getElementById("pdf-file").addEventListener("change", async (e) => {
    const f = e.target.files[0];
    if (!f) return;
    cur().pdf = { name: f.name, content: bufToBase64(await f.arrayBuffer()) };
    renderStatement();
    e.target.value = "";
  });
  document.getElementById("pdf-clear").addEventListener("click", () => {
    cur().pdf = null;
    renderStatement();
  });

  document.querySelectorAll("[data-tc-add]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const grp = btn.dataset.tcAdd;
      cur().testcases[grp].push({
        name: String(cur().testcases[grp].length + 1),
        in_content: "",
        in_is_base64: false,
        ans_content: "",
        ans_is_base64: false,
      });
      renderTestcases(grp);
      renderSidebar();
    });
  });

  const handleTcUpload = async (grp, fileList) => {
    const toB64 = document.getElementById("tc-binary-b64").checked;
    const map = new Map();
    for (const f of Array.from(fileList || [])) {
      const m = f.name.match(/^(.+)\.(in|ans|out)$/i);
      const base = m ? m[1] : f.name;
      const kind = m ? (m[2].toLowerCase() === "in" ? "in" : "ans") : "in";
      if (!map.has(base)) map.set(base, {});
      const slot = map.get(base);
      const buf = await f.arrayBuffer();
      const bytes = new Uint8Array(buf);
      const isBin = bytes.includes(0) || (kind === "in" && toB64);
      slot[`${kind}_content`] = isBin ? bufToBase64(buf) : new TextDecoder("utf-8").decode(bytes);
      slot[`${kind}_is_base64`] = isBin;
    }
    for (const [name, slot] of map.entries()) {
      cur().testcases[grp].push({
        name,
        in_content: slot.in_content || "",
        in_is_base64: Boolean(slot.in_is_base64),
        ans_content: slot.ans_content || "",
        ans_is_base64: Boolean(slot.ans_is_base64),
      });
    }
    renderTestcases(grp);
    renderSidebar();
  };

  document.getElementById("tc-upload-sample").addEventListener("change", (e) => { handleTcUpload("sample", e.target.files); e.target.value = ""; });
  document.getElementById("tc-upload-secret").addEventListener("change", (e) => { handleTcUpload("secret", e.target.files); e.target.value = ""; });

  document.querySelectorAll("[data-bucket-up]").forEach((input) => {
    input.addEventListener("change", async (e) => {
      const key = input.dataset.bucketUp;
      for (const f of Array.from(e.target.files || [])) {
        const buf = await f.arrayBuffer();
        const bytes = new Uint8Array(buf);
        const isBin = bytes.includes(0);
        cur()[key].push({
          name: f.name,
          content: isBin ? bufToBase64(buf) : new TextDecoder("utf-8").decode(bytes),
          is_base64: isBin,
        });
      }
      renderBuckets();
      renderSidebar();
      e.target.value = "";
    });
  });

  // --- Client-side ZIP Export (JSZip) ---
  const addProblemToZip = (folder, p) => {
    const title = (p.title || "").trim() || "Untitled Problem";
    const authors = Array.isArray(p.authors) ? p.authors.filter(Boolean) : [];
    const tl = Math.max(0.01, Math.min(60, Number(p.timelimit) || 1));
    const mem = Math.max(16, Math.min(4096, Math.round(Number(p.memory_limit) || 256)));
    const validation = p.validation === "custom" ? "custom" : "default";

    const pYaml = { name: title, limits: { memory: mem }, validation };
    if (p.source_text) pYaml.source = p.source_text;
    if (authors.length) pYaml.author = authors.join(", ");
    folder.file("problem.yaml", dumpYaml(pYaml) + "\n");

    const ini = [`name=${JSON.stringify(title)}`, `timelimit=${tl}`];
    if (validation === "custom") ini.push("special_compare=1");
    folder.file("domjudge-problem.ini", ini.join("\n") + "\n");

    const ojYaml = {
      title,
      allowed_languages: p.allowed_languages || [],
      visibility: p.visibility === "private" ? "private" : "public",
      judge_status: p.judge_status === "preparing" ? "preparing" : "ready",
      source_group: p.source_group || "",
      source_text: p.source_text || "",
      authors,
      no_extra_time: Boolean(p.no_extra_time),
      category: p.category === "unofficial" ? "unofficial" : "official",
      prefer_pdf: p.statement_mode === "pdf",
    };
    if (p.label) ojYaml.label = p.label;
    folder.file("oj.yaml", dumpYaml(ojYaml) + "\n");

    if (p.statement_mode === "pdf") {
      if (p.pdf && p.pdf.content) folder.file("problem_statement/problem.pdf", base64ToBytes(p.pdf.content));
      if ((p.sections.note || "").trim()) folder.file("problem_statement/note.md", p.sections.note.trim() + "\n");
    } else {
      ["description", "input", "output", "hint", "note"].forEach((sec) => {
        const txt = (p.sections[sec] || "").replace(/\r\n/g, "\n");
        if (txt.trim()) folder.file(`problem_statement/${sec}.md`, txt.trimEnd() + "\n");
      });
    }

    ["sample", "secret"].forEach((grp) => {
      const used = new Set();
      (p.testcases[grp] || []).forEach((tc, i) => {
        let base = safeName(String(tc.name || i + 1).replace(/\.(in|ans|out)$/i, ""), String(i + 1));
        let cand = base, n = 2;
        while (used.has(cand)) cand = `${base}_${n++}`;
        used.add(cand);
        folder.file(`data/${grp}/${cand}.in`, tc.in_is_base64 ? base64ToBytes(tc.in_content) : String(tc.in_content || "").replace(/\r\n/g, "\n"));
        folder.file(`data/${grp}/${cand}.ans`, tc.ans_is_base64 ? base64ToBytes(tc.ans_content) : String(tc.ans_content || "").replace(/\r\n/g, "\n"));
      });
    });

    [
      ["input_validators", "input_validators"],
      ["output_validators", "output_validators"],
      ["submissions_accepted", "submissions/accepted"],
      ["submissions_wrong_answer", "submissions/wrong_answer"],
    ].forEach(([key, dir]) => {
      (p[key] || []).forEach((f, i) => {
        const fname = safeName(f.name || `file_${i + 1}`, `file_${i + 1}`);
        folder.file(`${dir}/${fname}`, f.is_base64 ? base64ToBytes(f.content) : String(f.content || ""));
      });
    });
  };

  document.getElementById("export-btn").addEventListener("click", async () => {
    if (typeof JSZip === "undefined") return toast("JSZip을 불러오지 못했습니다. 네트워크 연결을 확인하세요.", "error");
    try {
      const zip = new JSZip();
      let filename = "package.zip";
      if (state.mode === "contest") {
        const cname = (state.contest.name || "").trim() || "Untitled Contest";
        const short = (state.contest.short_name || "").trim() || safeLabel(cname, "contest");
        const cYaml = { name: cname, "short-name": short };
        if ((state.contest.duration || "").trim()) cYaml.duration = state.contest.duration.trim();
        if ((state.contest.start_time || "").trim()) cYaml["start-time"] = state.contest.start_time.trim();
        zip.file("contest.yaml", dumpYaml(cYaml) + "\n");

        const pEntries = [];
        const usedLabels = new Set();
        state.problems.forEach((prob, idx) => {
          const def = idx < 26 ? String.fromCharCode(65 + idx) : `P${idx + 1}`;
          let lbl = safeLabel(prob.label || def, def);
          const orig = lbl;
          let k = 2;
          while (usedLabels.has(lbl)) lbl = `${orig}_${k++}`;
          usedLabels.add(lbl);
          addProblemToZip(zip.folder(`problems/${lbl}`), { ...prob, label: lbl });
          pEntries.push({ id: lbl, label: lbl, name: prob.title || `Problem ${lbl}`, time_limit: Number(prob.timelimit) || 1 });
        });
        zip.file("problems.yaml", dumpYaml({ problems: pEntries }) + "\n");
        filename = `${safeName(short, "contest")}.zip`;
      } else {
        const p = cur();
        addProblemToZip(zip, p);
        filename = `${safeName(p.title || "problem", "problem")}.zip`;
      }
      const blob = await zip.generateAsync({ type: "blob" });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = filename;
      document.body.appendChild(a);
      a.click();
      a.remove();
      URL.revokeObjectURL(url);
      toast(`${filename} 다운로드 완료`, "success");
    } catch {
      toast("ZIP 생성 중 오류가 발생했습니다.", "error");
    }
  });

  // --- Client-side ZIP Import (JSZip) ---
  const parseProblemFromMap = async (files, defaultLabel = "A") => {
    const readText = async (k) => (files.has(k) ? await files.get(k).async("string") : "");
    const readEntry = async (name, entry) => {
      const buf = await entry.async("arraybuffer");
      const bytes = new Uint8Array(buf);
      if (bytes.includes(0)) return { name, content: bufToBase64(buf), is_base64: true };
      try {
        return { name, content: new TextDecoder("utf-8", { fatal: true }).decode(bytes), is_base64: false };
      } catch {
        return { name, content: bufToBase64(buf), is_base64: true };
      }
    };

    const yMeta = files.has("problem.yaml") ? parseYaml(await readText("problem.yaml")) : {};
    const iMeta = files.has("domjudge-problem.ini") ? parseIni(await readText("domjudge-problem.ini")) : {};
    const ojKey = ["oj.yaml", "oj.yml", "ojoj.yaml", "ojoj.yml"].find((k) => files.has(k));
    const ojMeta = ojKey ? parseYaml(await readText(ojKey)) : {};

    const p = makeProblem(String(ojMeta.label || defaultLabel));
    p.title = String(ojMeta.title || yMeta.name || iMeta.name || defaultLabel);
    p.authors = Array.isArray(ojMeta.authors)
      ? ojMeta.authors.map(String)
      : String(ojMeta.authors || ojMeta.author || yMeta.author || "").split(",").map((s) => s.trim()).filter(Boolean);
    p.source_group = Array.isArray(ojMeta.source_group) ? ojMeta.source_group.join(" > ") : String(ojMeta.source_group || "");
    p.source_text = String(ojMeta.source_text || ojMeta.source || yMeta.source || "");
    const rawLangs = Array.isArray(ojMeta.allowed_languages) ? ojMeta.allowed_languages : [];
    p.allowed_languages = rawLangs.map(String).filter((l) => !KNOWN_LANGS.size || KNOWN_LANGS.has(l));
    p.visibility = String(ojMeta.visibility || "").toLowerCase() === "private" || ojMeta.is_public === false ? "private" : "public";
    p.judge_status = String(ojMeta.judge_status || "").toLowerCase() === "preparing" || ojMeta.is_preparing === true ? "preparing" : "ready";
    p.category = String(ojMeta.category || "").toLowerCase() === "unofficial" ? "unofficial" : "official";
    p.no_extra_time = Boolean(ojMeta.no_extra_time);
    p.timelimit = Number(iMeta.timelimit || (yMeta.limits && yMeta.limits.time_limit) || yMeta.timelimit || 1) || 1;
    p.memory_limit = Number((yMeta.limits && yMeta.limits.memory) || iMeta.memorylimit || 256) || 256;
    p.validation = String(yMeta.validation || "").includes("custom") || iMeta.special_compare === "1" ? "custom" : "default";

    for (const [path, entry] of files.entries()) {
      const low = path.toLowerCase();
      const fname = path.split("/").pop();
      if (low.startsWith("problem_statement/") || low.startsWith("statement/")) {
        const lf = fname.toLowerCase();
        if (lf === "description.md") p.sections.description = await entry.async("string");
        else if (lf === "input.md") p.sections.input = await entry.async("string");
        else if (lf === "output.md") p.sections.output = await entry.async("string");
        else if (lf === "hint.md") p.sections.hint = await entry.async("string");
        else if (lf === "note.md") p.sections.note = await entry.async("string");
        else if (lf.endsWith(".pdf") && !p.pdf) {
          p.pdf = { name: fname, content: bufToBase64(await entry.async("arraybuffer")) };
        }
      } else if (low.startsWith("input_validators/") || low.startsWith("input_validator/")) {
        p.input_validators.push(await readEntry(fname, entry));
      } else if (low.startsWith("output_validators/") || low.startsWith("output_validator/")) {
        p.output_validators.push(await readEntry(fname, entry));
      } else if (low.startsWith("submissions/accepted/")) {
        p.submissions_accepted.push(await readEntry(fname, entry));
      } else if (low.startsWith("submissions/wrong_answer/")) {
        p.submissions_wrong_answer.push(await readEntry(fname, entry));
      }
    }

    const tcMap = { sample: new Map(), secret: new Map() };
    for (const [path, entry] of files.entries()) {
      const m = path.match(/^data\/(sample|secret)\/([^/]+)\.(in|ans|out)$/i);
      if (!m) continue;
      const grp = m[1].toLowerCase();
      const name = m[2];
      const kind = m[3].toLowerCase() === "in" ? "in" : "ans";
      if (!tcMap[grp].has(name)) tcMap[grp].set(name, { name, in_content: "", in_is_base64: false, ans_content: "", ans_is_base64: false });
      const rec = await readEntry(name, entry);
      const slot = tcMap[grp].get(name);
      slot[`${kind}_content`] = rec.content;
      slot[`${kind}_is_base64`] = rec.is_base64;
    }
    p.testcases.sample = Array.from(tcMap.sample.values());
    p.testcases.secret = Array.from(tcMap.secret.values());

    p.statement_mode = ojMeta.prefer_pdf === true || (p.pdf && !p.sections.description.trim()) ? "pdf" : "markdown";
    return p;
  };

  document.getElementById("import-file").addEventListener("change", async (e) => {
    const file = e.target.files[0];
    if (!file) return;
    if (typeof JSZip === "undefined") return toast("JSZip을 불러오지 못했습니다.", "error");
    try {
      const zip = await JSZip.loadAsync(await file.arrayBuffer());
      const all = new Map();
      zip.forEach((relPath, entry) => {
        if (entry.dir) return;
        const norm = relPath.replace(/\\/g, "/").replace(/^\/+/, "");
        if (!norm || norm.includes("..") || norm.includes("__MACOSX")) return;
        all.set(norm, entry);
      });

      const hasContestYaml = all.has("contest.yaml") || all.has("contest.yml");
      const labels = [];
      for (const k of all.keys()) {
        const m = k.match(/^problems\/([^/]+)\/(problem\.yaml|domjudge-problem\.ini|oj\.yaml|ojoj\.yaml)$/);
        if (m && !labels.includes(m[1])) labels.push(m[1]);
      }

      if (hasContestYaml || labels.length) {
        const cKey = all.has("contest.yaml") ? "contest.yaml" : all.has("contest.yml") ? "contest.yml" : null;
        const cMeta = cKey ? parseYaml(await all.get(cKey).async("string")) : {};
        state.mode = "contest";
        state.contest = {
          name: String(cMeta.name || ""),
          short_name: String(cMeta["short-name"] || cMeta.short_name || ""),
          duration: String(cMeta.duration || ""),
          start_time: String(cMeta["start-time"] || cMeta.start_time || ""),
        };
        const loaded = [];
        for (const lbl of labels.sort()) {
          const pfx = `problems/${lbl}/`;
          const sub = new Map();
          for (const [k, v] of all.entries()) {
            if (k.startsWith(pfx)) sub.set(k.slice(pfx.length), v);
          }
          loaded.push(await parseProblemFromMap(sub, lbl));
        }
        state.problems = loaded.length ? loaded : [makeProblem("A")];
      } else {
        let sub = all;
        if (!sub.has("problem.yaml") && !sub.has("domjudge-problem.ini")) {
          const tops = new Set(Array.from(all.keys()).filter((k) => k.includes("/")).map((k) => k.split("/")[0]));
          if (tops.size === 1) {
            const pfx = `${Array.from(tops)[0]}/`;
            sub = new Map();
            for (const [k, v] of all.entries()) {
              if (k.startsWith(pfx)) sub.set(k.slice(pfx.length), v);
            }
          }
        }
        state.mode = "single";
        state.contest = { name: "", short_name: "", duration: "", start_time: "" };
        state.problems = [await parseProblemFromMap(sub, "A")];
      }
      state.activeIndex = 0;
      renderAll();
      toast(`${file.name} 불러오기 완료 (${state.problems.length}개 문제)`, "success");
    } catch {
      toast("ZIP 불러오기에 실패했습니다.", "error");
    } finally {
      e.target.value = "";
    }
  });

  renderAll();
})();
