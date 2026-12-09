/* PDF 预览 + 选中批注（PDF.js 4.10，本地打包在 static/vendor/pdfjs，站点 CSP 只允许同源脚本）。
 * 页面上一个 [data-pdfv] 容器：按需渲染每一页（画布 + 文字层），选中文字后弹出「批注」，
 * 批注存到 /api/artifacts/<id>/annotations，位置按页面宽高的比例存，缩放后照样对得上。 */
import * as pdfjsLib from "./vendor/pdfjs/pdf.min.mjs";

const root = document.querySelector("[data-pdfv]");
if (root) init(root);

function el(tag, cls, text) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text != null) e.textContent = text;
  return e;
}

function cleanText(s) {
  return s.replace(/\s+/g, " ")
    .replace(/([⺀-鿿＀-￯　-〿]) (?=[⺀-鿿＀-￯　-〿])/g, "$1")
    .trim();
}

function init(root) {
  pdfjsLib.GlobalWorkerOptions.workerSrc = root.dataset.worker;
  const vendor = new URL("./", new URL(root.dataset.worker, location.href)).href;
  const csrf = (document.querySelector('meta[name="csrf-token"]') || {}).content || "";
  const base = root.dataset.base;
  const mode = root.dataset.mode;
  const pagesEl = root.querySelector("[data-pdfv-pages]");
  const listEl = root.querySelector("[data-pdfv-list]");
  const countEl = root.querySelector("[data-pdfv-count]");
  const openLink = root.querySelector("[data-pdfv-open]");
  const toTaskBtn = root.querySelector("[data-ann-to-task]");
  const toFeedbackBtn = root.querySelector("[data-ann-to-feedback]");

  const st = { doc: null, artifact: null, anns: [], pages: [], zoom: 1, token: 0, observer: null, sel: null, width: 0 };

  // ------------------------------------------------------------------ 加载
  async function load(src, artifact) {
    const token = ++st.token;
    pagesEl.replaceChildren(el("p", "muted small pdfv-loading", "正在加载 PDF……"));
    if (st.doc) { st.doc.destroy(); st.doc = null; }
    st.artifact = artifact;
    if (openLink) openLink.href = src;
    let doc;
    try {
      [doc] = await Promise.all([
        // cMapUrl：书稿里代码用的仿宋（FandolFang）等 CID 字体没有 ToUnicode，PDF.js 要靠 CMap 才能加载，
        // 不给就整段中文不显示（浏览器自带阅读器不受影响）。standard_fonts 给没嵌入字体的 PDF 用。
        pdfjsLib.getDocument({ url: src, isEvalSupported: false, withCredentials: true,
          cMapUrl: vendor + "cmaps/", cMapPacked: true, standardFontDataUrl: vendor + "standard_fonts/" }).promise,
        loadAnns(),
      ]);
    } catch (e) {
      if (token === st.token) pagesEl.replaceChildren(el("p", "flash flash-error", "PDF 加载失败：" + (e && e.message || e)));
      return;
    }
    if (token !== st.token) { doc.destroy(); return; }
    st.doc = doc;
    await buildPages();
  }

  async function loadAnns() {
    try {
      const r = await fetch(`${base}/api/artifacts/${st.artifact}/annotations`, { credentials: "same-origin" });
      st.anns = r.ok ? (await r.json()).annotations : [];
    } catch (e) { st.anns = []; }
    renderList();
  }

  // ------------------------------------------------------------------ 页面
  async function buildPages(keepPage) {
    const doc = st.doc;
    if (!doc) return;
    if (st.observer) st.observer.disconnect();
    const first = await doc.getPage(1);
    const vp1 = first.getViewport({ scale: 1 });
    st.width = pagesEl.clientWidth;
    const avail = Math.max(260, st.width - 26);
    const scale = (avail / vp1.width) * st.zoom;
    st.scale = scale;
    st.pages = [];
    const frag = document.createDocumentFragment();
    for (let i = 1; i <= doc.numPages; i++) {
      const div = el("div", "pdfv-page");
      div.dataset.page = i;
      div.style.setProperty("--scale-factor", scale);
      div.style.width = Math.floor(vp1.width * scale) + "px";
      div.style.height = Math.floor(vp1.height * scale) + "px";
      const num = el("span", "pdfv-num", `${i} / ${doc.numPages}`);
      div.append(num);
      frag.append(div);
      st.pages.push({ div, rendered: false });
    }
    pagesEl.replaceChildren(frag);
    st.observer = new IntersectionObserver((entries) => {
      entries.forEach((en) => { if (en.isIntersecting) renderPage(Number(en.target.dataset.page)); });
    }, { root: null, rootMargin: "800px 0px" });
    st.pages.forEach((p) => st.observer.observe(p.div));
    if (keepPage) goTo(keepPage, false);
  }

  async function renderPage(n) {
    const p = st.pages[n - 1];
    if (!p || p.rendered) return;
    p.rendered = true;
    const token = st.token, scale = st.scale;
    const page = await st.doc.getPage(n);
    if (token !== st.token || scale !== st.scale) return;
    const vp = page.getViewport({ scale });
    const dpr = Math.min(window.devicePixelRatio || 1, 2);
    const canvas = el("canvas", "pdfv-canvas");
    canvas.width = Math.floor(vp.width * dpr);
    canvas.height = Math.floor(vp.height * dpr);
    p.div.style.width = Math.floor(vp.width) + "px";
    p.div.style.height = Math.floor(vp.height) + "px";
    const hl = el("div", "pdfv-hl");
    const text = el("div", "textLayer");
    p.div.prepend(canvas, hl, text);
    await page.render({
      canvasContext: canvas.getContext("2d"), viewport: vp,
      transform: dpr !== 1 ? [dpr, 0, 0, dpr, 0, 0] : null,
    }).promise;
    const tl = new pdfjsLib.TextLayer({ textContentSource: page.streamTextContent(), container: text, viewport: vp });
    await tl.render();
    const end = el("div", "endOfContent");
    text.append(end);
    // 让选择在空白处拖动时也顺滑（PDF.js 官方查看器的做法）
    text.addEventListener("mousedown", () => text.classList.add("selecting"));
    document.addEventListener("mouseup", () => text.classList.remove("selecting"));
    drawHighlights(n);
  }

  function drawHighlights(n) {
    const p = st.pages[n - 1];
    if (!p) return;
    const hl = p.div.querySelector(".pdfv-hl");
    if (!hl) return;
    hl.replaceChildren();
    st.anns.filter((a) => a.page === n).forEach((a) => {
      (a.rects || []).forEach((r) => {
        const box = el("div", "pdfv-mark" + (a.status !== "open" ? " done" : ""));
        box.dataset.ann = a.id;
        box.style.left = r[0] * 100 + "%";
        box.style.top = r[1] * 100 + "%";
        box.style.width = r[2] * 100 + "%";
        box.style.height = r[3] * 100 + "%";
        box.title = `${a.username}：${a.comment}`;
        hl.append(box);
      });
    });
  }

  function goTo(n, flashId) {
    const p = st.pages[n - 1];
    if (!p) return;
    p.div.scrollIntoView({ behavior: "smooth", block: "start" });
    renderPage(n);
    if (flashId) {
      setTimeout(() => {
        p.div.querySelectorAll(`.pdfv-mark[data-ann="${flashId}"]`).forEach((m) => {
          m.classList.remove("flash"); void m.offsetWidth; m.classList.add("flash");
        });
      }, 500);
    }
  }

  // ------------------------------------------------------------------ 选中 → 批注
  const pin = el("button", "btn btn-small btn-primary pdfv-pin", "批注");
  pin.type = "button";
  const pop = el("form", "pdfv-pop card");
  const popQuote = el("blockquote", "ann-quote");
  const popText = el("textarea");
  popText.rows = 3; popText.maxLength = 4000; popText.required = true;
  popText.placeholder = "这里哪里不对、希望怎么改";
  const popRow = el("div", "pdfv-pop-row");
  const popSave = el("button", "btn btn-small btn-primary", "保存批注"); popSave.type = "submit";
  const popCancel = el("button", "btn btn-small", "取消"); popCancel.type = "button";
  const popErr = el("span", "small err-text");
  popRow.append(popSave, popCancel, popErr);
  pop.append(popQuote, popText, popRow);

  function hidePin() { pin.remove(); }
  function hidePop() { pop.remove(); popText.value = ""; popErr.textContent = ""; st.sel = null; }

  function readSelection() {
    const sel = window.getSelection();
    if (!sel || sel.isCollapsed || !sel.rangeCount) return null;
    const range = sel.getRangeAt(0);
    const startNode = range.startContainer.nodeType === 1 ? range.startContainer : range.startContainer.parentElement;
    const pageDiv = startNode && startNode.closest(".pdfv-page");
    if (!pageDiv || !pagesEl.contains(pageDiv)) return null;
    const quote = cleanText(sel.toString());
    if (!quote) return null;
    const pr = pageDiv.getBoundingClientRect();
    let rects = Array.from(range.getClientRects())
      .filter((r) => r.width > 1 && r.height > 1 && r.bottom > pr.top && r.top < pr.bottom)
      .map((r) => ({ l: Math.max(r.left, pr.left), t: Math.max(r.top, pr.top),
                     r: Math.min(r.right, pr.right), b: Math.min(r.bottom, pr.bottom) }));
    // 同一行相邻的小块合并
    rects.sort((a, b) => a.t - b.t || a.l - b.l);
    const merged = [];
    rects.forEach((r) => {
      const last = merged[merged.length - 1];
      if (last && Math.abs(last.t - r.t) < 3 && Math.abs(last.b - r.b) < 3 && r.l <= last.r + 4) {
        last.r = Math.max(last.r, r.r); last.l = Math.min(last.l, r.l);
      } else merged.push({ ...r });
    });
    const W = pr.width, H = pr.height;
    return {
      page: Number(pageDiv.dataset.page), pageDiv, quote,
      rects: merged.slice(0, 200).map((r) => [(r.l - pr.left) / W, (r.t - pr.top) / H, (r.r - r.l) / W, (r.b - r.t) / H]),
      anchor: merged.length ? merged[merged.length - 1] : null, pr,
    };
  }

  function onSelectEnd(e) {
    if (e && (pin.contains(e.target) || pop.contains(e.target))) return;
    setTimeout(() => {
      if (pop.isConnected) return;
      const s = readSelection();
      if (!s || !s.anchor) { hidePin(); return; }
      st.sel = s;
      pin.style.left = Math.min(s.anchor.r - s.pr.left, s.pr.width - 70) + "px";
      pin.style.top = (s.anchor.b - s.pr.top + 6) + "px";
      s.pageDiv.append(pin);
    }, 10);
  }
  pagesEl.addEventListener("mouseup", onSelectEnd);
  pagesEl.addEventListener("touchend", onSelectEnd);
  document.addEventListener("selectionchange", () => {
    if (!pin.isConnected || pop.isConnected) return;
    const sel = window.getSelection();
    if (!sel || sel.isCollapsed) hidePin();
  });

  pin.addEventListener("mousedown", (e) => e.preventDefault());   // 别让点击把选区清掉
  pin.addEventListener("click", () => {
    const s = st.sel;
    if (!s) return;
    hidePin();
    popQuote.textContent = s.quote.length > 160 ? s.quote.slice(0, 160) + "……" : s.quote;
    pop.style.top = (s.anchor.b - s.pr.top + 6) + "px";
    s.pageDiv.append(pop);
    popText.focus();
  });
  popCancel.addEventListener("click", hidePop);
  pop.addEventListener("submit", async (e) => {
    e.preventDefault();
    const s = st.sel;
    if (!s || !popText.value.trim()) return;
    popSave.disabled = true; popErr.textContent = "";
    const fd = new FormData();
    fd.append("csrf", csrf);
    fd.append("page", s.page);
    fd.append("quote", s.quote);
    fd.append("comment", popText.value.trim());
    fd.append("rects", JSON.stringify(s.rects));
    try {
      const r = await fetch(`${base}/api/artifacts/${st.artifact}/annotations`, {
        method: "POST", body: fd, credentials: "same-origin", headers: { Accept: "application/json" },
      });
      const data = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(data.detail || ("HTTP " + r.status));
      st.anns.push(data.annotation);
      st.anns.sort((a, b) => a.page - b.page || a.id - b.id);
      window.getSelection().removeAllRanges();
      hidePop();
      drawHighlights(s.page);
      renderList();
    } catch (err) {
      popErr.textContent = "保存失败：" + err.message;
    } finally {
      popSave.disabled = false;
    }
  });

  // ------------------------------------------------------------------ 批注列表
  const STATUS = { open: "未处理", used: "已转任务", resolved: "已处理" };

  async function post(url) {
    const fd = new FormData();
    fd.append("csrf", csrf);
    const r = await fetch(url, { method: "POST", body: fd, credentials: "same-origin", headers: { Accept: "application/json" } });
    const data = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(data.detail || ("HTTP " + r.status));
    return data;
  }

  function renderList() {
    if (!listEl) return;
    const open = st.anns.filter((a) => a.status === "open").length;
    if (countEl) countEl.textContent = st.anns.length ? `共 ${st.anns.length} 条，未处理 ${open} 条` : "";
    if (!st.anns.length) {
      listEl.replaceChildren(el("li", "muted small", "还没有批注。选中 PDF 里的一段文字就能写。"));
      updateButtons();
      return;
    }
    listEl.replaceChildren(...st.anns.map((a) => {
      const li = el("li", "ann-item" + (a.status !== "open" ? " done" : ""));
      const meta = el("div", "ann-meta");
      if (mode === "book" && a.status === "open" && a.can_resolve) {
        const cb = el("input"); cb.type = "checkbox"; cb.value = a.id; cb.dataset.annPick = "";
        cb.setAttribute("aria-label", `选中第 ${a.page} 页这条批注`);
        cb.addEventListener("change", updateButtons);
        meta.append(cb);
      }
      const pg = el("button", "ann-page", `第 ${a.page} 页`); pg.type = "button";
      pg.addEventListener("click", () => goTo(a.page, a.id));
      meta.append(pg, document.createTextNode(` ${a.username} · ${a.created_at} · `));
      const stt = el("span", "ann-status", STATUS[a.status] || a.status);
      if (a.status === "used" && a.used_in_task) {
        const link = el("a", "", `任务 #${a.used_in_task}`); link.href = `${base}/tasks/${a.used_in_task}`;
        stt.append(" ", link);
      }
      meta.append(stt);
      li.append(meta);
      if (a.quote) li.append(el("blockquote", "ann-quote", a.quote));
      li.append(el("p", "ann-comment", a.comment));
      const acts = el("div", "ann-acts");
      if (a.status !== "used" && a.can_resolve) {   // 服务器说了算：批注作者、对应章负责人、管理员
        const b = el("button", "btn-link", a.status === "open" ? "标为已处理" : "重新打开"); b.type = "button";
        b.addEventListener("click", async () => {
          try { const d = await post(`${base}/api/annotations/${a.id}/resolve`); a.status = d.status; renderList(); drawHighlights(a.page); }
          catch (e) { alert(e.message); }
        });
        acts.append(b);
      }
      if (a.can_delete) {
        const b = el("button", "btn-link danger", "删除"); b.type = "button";
        b.addEventListener("click", async () => {
          if (!confirm("删除这条批注？")) return;
          try { await post(`${base}/api/annotations/${a.id}/delete`); st.anns = st.anns.filter((x) => x !== a); renderList(); drawHighlights(a.page); }
          catch (e) { alert(e.message); }
        });
        acts.append(b);
      }
      li.append(acts);
      return li;
    }));
    updateButtons();
  }

  function picked() { return Array.from(root.querySelectorAll("[data-ann-pick]:checked")).map((c) => c.value); }
  function updateButtons() {
    if (toTaskBtn) {
      const n = picked().length;
      toTaskBtn.disabled = !n;
      toTaskBtn.textContent = n ? `用勾选的 ${n} 条批注新建维护任务` : "用勾选的批注新建维护任务";
    }
    if (toFeedbackBtn) toFeedbackBtn.disabled = !st.anns.some((a) => a.status === "open");
  }
  if (toTaskBtn) toTaskBtn.addEventListener("click", () => {
    const ids = picked();
    if (ids.length) location.href = `${base}/tasks/new?kind=maintain&ann=${ids.join(",")}`;
  });
  if (toFeedbackBtn) toFeedbackBtn.addEventListener("click", () => {
    const ta = document.querySelector(".reject-form textarea[name=feedback]");
    if (!ta) return;
    const name = (root.querySelector("[data-pdfv-tab].on") || {}).textContent || "PDF";
    const lines = st.anns.filter((a) => a.status === "open").map((a, i) => {
      const q = a.quote.length > 200 ? a.quote.slice(0, 200) + "……" : a.quote;
      return `${i + 1}. ${name.trim()} 第 ${a.page} 页「${q}」：${a.comment}（${a.username}）`;
    });
    ta.value = (ta.value.trim() ? ta.value.trim() + "\n\n" : "") + "按下面的批注修改：\n" + lines.join("\n");
    ta.scrollIntoView({ behavior: "smooth", block: "center" });
    ta.focus();
  });

  // ------------------------------------------------------------------ 切换、缩放、窗口变化
  root.querySelectorAll("[data-pdfv-tab]").forEach((b) => b.addEventListener("click", () => {
    root.querySelectorAll("[data-pdfv-tab]").forEach((x) => { x.classList.remove("on"); x.setAttribute("aria-selected", "false"); });
    b.classList.add("on"); b.setAttribute("aria-selected", "true");
    hidePin(); hidePop();
    load(b.dataset.src, b.dataset.artifact);
  }));

  function currentPage() {
    const mid = window.innerHeight / 3;
    const p = st.pages.find((x) => { const r = x.div.getBoundingClientRect(); return r.bottom > mid; });
    return p ? Number(p.div.dataset.page) : 1;
  }
  root.querySelectorAll("[data-pdfv-zoom]").forEach((b) => b.addEventListener("click", () => {
    const z = Math.min(2.5, Math.max(0.5, st.zoom * (b.dataset.pdfvZoom === "1" ? 1.25 : 0.8)));
    if (z === st.zoom || !st.doc) return;
    st.zoom = z;
    const keep = currentPage();
    hidePin(); hidePop(); st.token++;
    buildPages(keep);
  }));
  let rt;
  window.addEventListener("resize", () => {
    clearTimeout(rt);
    rt = setTimeout(() => {
      if (!st.doc || Math.abs(pagesEl.clientWidth - st.width) < 40) return;
      const keep = currentPage();
      hidePin(); hidePop(); st.token++;
      buildPages(keep);
    }, 250);
  });

  load(root.dataset.src, root.dataset.artifact);
}
