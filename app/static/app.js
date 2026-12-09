/* BookSmith 前端：SSE 实时进度、确认对话框、表单小交互。无依赖。 */
(function () {
  "use strict";

  var STATUS_LABELS = {
    queued: "排队中", running: "进行中", awaiting_outline: "待确认大纲",
    awaiting_review: "待审核", merging: "合并中", merged: "已合并", rejected: "已打回",
    failed: "失败", cancelled: "已取消"
  };
  var ACTIVE = { queued: true, running: true };

  function $(sel, root) { return (root || document).querySelector(sel); }
  function $all(sel, root) { return Array.prototype.slice.call((root || document).querySelectorAll(sel)); }

  var spotlight = window.matchMedia("(hover: hover) and (pointer: fine) and (prefers-reduced-motion: no-preference)");
  $all(".spot").forEach(function (card) {
    card.addEventListener("pointermove", function (event) {
      if (!spotlight.matches) return;
      var bounds = card.getBoundingClientRect();
      card.style.setProperty("--light-x", (event.clientX - bounds.left) + "px");
      card.style.setProperty("--light-y", (event.clientY - bounds.top) + "px");
    });
  });

  // ---------- 确认对话框 + 防重复提交 ----------
  document.addEventListener("submit", function (e) {
    var form = e.target;
    var msg = form.getAttribute("data-confirm");
    if (msg && !window.confirm(msg)) { e.preventDefault(); return; }
    var input = form.querySelector('input[type=file][data-max-bytes]');
    if (input && input.files) {
      var total = 0, max = parseInt(input.getAttribute("data-max-bytes"), 10);
      for (var i = 0; i < input.files.length; i++) total += input.files[i].size;
      if (total > max) {
        e.preventDefault();
        window.alert("附件总大小超过 " + Math.round(max / 1048576) + " MB，请压缩或分开提交。");
        return;
      }
    }
    var btns = $all("button[type=submit]", form);
    setTimeout(function () { btns.forEach(function (b) { b.disabled = true; }); }, 0);
  });

  // ---------- 筛选下拉自动提交 ----------
  $all("select[data-autosubmit]").forEach(function (s) {
    s.addEventListener("change", function () { s.form.submit(); });
  });

  // ---------- 新建任务：按能力显示参数 ----------
  var kindForm = $("[data-kind-form]");
  if (kindForm) {
    kindForm.classList.add("js");
    var sync = function () {
      var checked = $("input[name=kind]:checked", kindForm);
      var kind = checked ? checked.value : "";
      $all("[data-for-kind]", kindForm).forEach(function (el) {
        var kinds = el.getAttribute("data-for-kind").split(" ");
        el.classList.toggle("hidden", kinds.indexOf(kind) < 0);
      });
      $all("[data-hint-kind]", kindForm).forEach(function (el) {
        var kinds = el.getAttribute("data-hint-kind").split(" ");
        el.style.display = kinds.indexOf(kind) < 0 ? "none" : "";
      });
    };
    $all("input[name=kind]", kindForm).forEach(function (r) { r.addEventListener("change", sync); });
    sync();
  }

  // ---------- 会随内容变高的文本框（章节号可以写好几行） ----------
  $all("textarea[data-autogrow]").forEach(function (t) {
    var fit = function () { t.style.height = "auto"; t.style.height = t.scrollHeight + 2 + "px"; };
    t.style.overflowY = "hidden";
    t.style.resize = "none";
    t.addEventListener("input", fit);
    fit();
  });

  // ---------- 复制邀请码 ----------
  $all("[data-copy]").forEach(function (b) {
    b.addEventListener("click", function () {
      var text = b.getAttribute("data-copy");
      var done = function () { b.textContent = "已复制"; setTimeout(function () { b.textContent = "复制"; }, 1500); };
      if (navigator.clipboard && window.isSecureContext) {
        navigator.clipboard.writeText(text).then(done, function () { window.prompt("复制邀请码：", text); });
      } else {
        window.prompt("复制邀请码：", text);
      }
    });
  });

  // ---------- 多个 PDF 切换 ----------
  var tabs = $("[data-pdf-tabs]");
  if (tabs) {
    var frame = $("[data-pdf-frame]"), openLink = $("[data-pdf-open]");
    $all("a[data-pdf-src]", tabs).forEach(function (a) {
      a.addEventListener("click", function (e) {
        e.preventDefault();
        $all("a", tabs).forEach(function (x) { x.classList.remove("on"); });
        a.classList.add("on");
        frame.src = a.getAttribute("data-pdf-src");
        if (openLink) openLink.href = a.getAttribute("data-pdf-src");
      });
    });
  }

  // ---------- 任务详情：进度的三种显示方式（照 Claude Desktop：简洁 / 思考 / 详细） ----------
  // 每个步骤（ev-step 分隔）是一块：
  //   简洁：只留智能体说的话、提醒/出错、这一步的结果（最后一条普通记录）；其余（读改文件、运行命令、思考、过程记录）
  //         收成一行「▸ 展开 N 条」，点开后在原位置显示，再点「▾ 收起」收回去；
  //   思考：同简洁，另外把智能体的思考单独显示出来；
  //   详细：全部展开，不折叠。
  var viewRoot = $("[data-view-root]");
  var refold = function () {};
  if (viewRoot) {
    var evList = $("[data-events]", viewRoot);
    var opened = [];                 // 用户手动展开的步骤（存分隔行元素）
    var isOpen = function (h) { return opened.indexOf(h) >= 0; };
    refold = function () {
      var view = viewRoot.getAttribute("data-view");
      $all("li.ev-fold, li.ev-note", evList).forEach(function (x) { x.remove(); });
      var blocks = [], cur = null, anyThink = false;
      Array.prototype.forEach.call(evList.children, function (li) {
        if (li.classList.contains("ev-step")) { cur = { head: li, items: [] }; blocks.push(cur); }
        else if (li.classList.contains("ev")) {
          if (!cur) { cur = { head: null, items: [] }; blocks.push(cur); }
          cur.items.push(li);
          if (li.classList.contains("ev-think")) anyThink = true;
        }
      });
      blocks.forEach(function (b) {
        var keep = [];
        if (view === "verbose") keep = b.items.slice();
        else {
          var lastInfo = null;
          b.items.forEach(function (x) {
            var c = x.classList;
            if (c.contains("ev-say") || c.contains("ev-warn") || c.contains("ev-error")) keep.push(x);
            else if (c.contains("ev-think")) { if (view === "thinking") keep.push(x); }
            else if (c.contains("ev-info")) lastInfo = x;
          });
          if (lastInfo) keep.push(lastInfo);
          if (!keep.length && b.items.length) keep.push(b.items[b.items.length - 1]);
        }
        var hidden = b.items.filter(function (x) { return keep.indexOf(x) < 0; });
        var open = b.head && isOpen(b.head);
        b.items.forEach(function (x) { x.classList.toggle("hid", keep.indexOf(x) < 0 && !open); });
        if (!hidden.length) return;
        var tools = hidden.filter(function (x) { return x.classList.contains("ev-tool"); }).length;
        var thinks = hidden.filter(function (x) { return x.classList.contains("ev-think"); }).length;
        var other = hidden.length - tools - thinks;
        var what = [tools ? tools + " 个操作" : "", thinks ? thinks + " 段思考" : "", other ? other + " 条过程记录" : ""]
          .filter(Boolean).join("、");
        var f = document.createElement("li");
        f.className = "ev-fold";
        var btn = document.createElement("button");
        btn.type = "button";
        btn.setAttribute("aria-expanded", open ? "true" : "false");
        btn.textContent = open ? "▾ 收起（" + what + "）" : "▸ 展开 " + what;
        btn.addEventListener("click", function () {
          if (!b.head) return;
          var i = opened.indexOf(b.head);
          if (i >= 0) opened.splice(i, 1); else opened.push(b.head);
          refold();
        });
        f.appendChild(btn);
        var anchor = b.head ? b.head.nextSibling : b.items[0];
        evList.insertBefore(f, anchor);
      });
      if (view === "thinking" && !anyThink) {
        var n = document.createElement("li");
        n.className = "ev-note";
        n.textContent = "这个任务没有记录思考过程：11 月 30 日晚上之后提交的任务才会记录智能体的思考。";
        evList.insertBefore(n, evList.firstChild);
      }
    };
    var setView = function (view) {
      viewRoot.setAttribute("data-view", view);
      $all("[data-view-seg] button", viewRoot).forEach(function (b) {
        var on = b.getAttribute("data-view") === view;
        b.classList.toggle("on", on);
        b.setAttribute("aria-pressed", on ? "true" : "false");
      });
      opened = [];
      refold();
    };
    var saved = "normal";
    try { saved = localStorage.getItem("booksmith-view") || "normal"; } catch (e) {}
    $all("[data-view-seg] button", viewRoot).forEach(function (b) {
      b.addEventListener("click", function () {
        var v = b.getAttribute("data-view");
        try { localStorage.setItem("booksmith-view", v); } catch (e) {}
        setView(v);
      });
    });
    setView(["normal", "thinking", "verbose"].indexOf(saved) >= 0 ? saved : "normal");
  }

  // ---------- 任务详情：SSE 实时进度 ----------
  var live = $("[data-task-live]");
  if (live && window.EventSource) {
    var initialStatus = live.getAttribute("data-status");
    var lastId = parseInt(live.getAttribute("data-last-id") || "0", 10);
    var sseUrl = live.getAttribute("data-sse-url");
    var list = $("[data-events]"), stepEl = $("[data-current-step]");
    var stateEl = $("[data-live-state]"), spinner = $("[data-spinner]");
    var badge = $("[data-status-badge]", live), qpos = $("[data-queue-pos]");
    var es = null, retryDelay = 2000, finished = false;

    var setState = function (text) { if (stateEl) stateEl.textContent = text; };

    var planBox = $("[data-plan]"), planList = $("[data-plan-list]"), planCount = $("[data-plan-count]");
    var showPlan = function (todos) {
      if (!planBox || !Array.isArray(todos)) return;
      planList.textContent = "";
      var done = 0;
      todos.forEach(function (t) {
        var li = document.createElement("li");
        li.className = "plan-" + (t.status || "pending");
        li.textContent = t.content || "";
        if (t.status === "completed") done++;
        planList.appendChild(li);
      });
      if (planCount) planCount.textContent = done + "/" + todos.length;
      planBox.hidden = todos.length === 0;
    };

    var addEvent = function (ev) {
      if (ev.id <= lastId) return;
      lastId = ev.id;
      if (ev.level === "plan") {           // 智能体更新了计划：刷新清单，不进事件流
        try { showPlan(JSON.parse(ev.message)); } catch (e) {}
        return;
      }
      var evs = list.querySelectorAll("li.ev");
      var prev = evs.length ? evs[evs.length - 1].querySelector("b") : null;
      if (!prev || prev.textContent !== (ev.step || "")) {
        var h = document.createElement("li"); h.className = "ev-step"; h.textContent = ev.step || "";
        list.appendChild(h);
      }
      var li = document.createElement("li");
      li.className = "ev ev-" + (ev.level || "info");
      var t = document.createElement("time"); t.textContent = (ev.ts || "").slice(11, 19);
      var b = document.createElement("b"); b.textContent = ev.step || "";
      var s;
      if (ev.html) {        // 智能体说的话、思考：服务器已按安全规则渲染好 Markdown
        s = document.createElement("div"); s.className = "md ev-md"; s.innerHTML = ev.html;
      } else {
        s = document.createElement("span"); s.textContent = ev.message || "";
      }
      li.appendChild(t); li.appendChild(b); li.appendChild(s);
      list.appendChild(li);
      refold();
      list.scrollTop = list.scrollHeight;
      if (stepEl) stepEl.textContent = (ev.step ? ev.step + "：" : "") + (ev.message || "");
    };

    var setStatus = function (info) {
      if (badge) {
        badge.textContent = info.label || STATUS_LABELS[info.status] || info.status;
        badge.className = "badge badge-" + info.status;
      }
      if (qpos) qpos.textContent = info.status !== "queued" ? "" :
        (info.ahead ? "前面还有 " + info.ahead + " 个任务，轮到它会自动开始" : "马上开始");
      if (spinner) spinner.classList.toggle("on", !!ACTIVE[info.status]);
    };

    var connect = function () {
      if (finished) return;
      es = new EventSource(sseUrl + "?after=" + lastId);
      es.addEventListener("open", function () { retryDelay = 2000; setState(ACTIVE[initialStatus] ? "实时更新中…" : ""); });
      es.addEventListener("log", function (m) { try { addEvent(JSON.parse(m.data)); } catch (e) {} });
      es.addEventListener("status", function (m) {
        try { setStatus(JSON.parse(m.data)); } catch (e) {}
      });
      // 服务器到了单条连接的最长时长会发 reconnect 再断开：马上重连，从最后收到的那条接着推
      es.addEventListener("reconnect", function () {
        es.close();
        if (!finished) connect();
      });
      es.addEventListener("done", function (m) {
        finished = true;
        es.close();
        var st = initialStatus;
        try { st = JSON.parse(m.data).status; } catch (e) {}
        setState("");
        if (spinner) spinner.classList.remove("on");
        if (st !== initialStatus) {
          setState("任务状态已更新，正在刷新页面…");
          setTimeout(function () { window.location.reload(); }, 600);
        }
      });
      es.addEventListener("error", function () {
        if (finished) return;
        // 浏览器会按 retry 自动重连；若连接已彻底关闭（如 401/网络切换），手动退避重连
        if (es.readyState === EventSource.CLOSED) {
          setState("连接中断，" + Math.round(retryDelay / 1000) + " 秒后重连…");
          setTimeout(connect, retryDelay);
          retryDelay = Math.min(retryDelay * 2, 30000);
        } else {
          setState("连接中断，正在重连…");
        }
      });
    };
    // 已结束的任务也连一次：拿到 done 就关闭，不会反复重连
    connect();
    document.addEventListener("visibilitychange", function () {
      if (!document.hidden && !finished && es && es.readyState === EventSource.CLOSED) connect();
    });
  }
})();

/* 我的模型：服务商预设、设备码登录轮询 */
(function () {
  "use strict";
  var form = document.querySelector("[data-key-form]");
  if (form) {
    var sel = form.querySelector("[data-preset]"), site = form.querySelector("[data-preset-site]");
    var model = form.querySelector("[data-model-input]"), custom = form.querySelector("[data-custom-only]");
    var sync = function () {
      var opt = sel.options[sel.selectedIndex];
      var isCustom = sel.value === "custom";
      custom.style.display = isCustom ? "" : "none";
      custom.querySelector("input").required = isCustom;
      model.placeholder = opt.getAttribute("data-model") ? "留空用默认：" + opt.getAttribute("data-model") : "必填，例如 gpt-4o-mini";
      model.required = isCustom;
      site.textContent = opt.getAttribute("data-site") ? "Key 在 " + opt.getAttribute("data-site") + " 申请。" : "填服务商给的接口地址（一般以 /v1 结尾）和模型 ID。";
    };
    sel.addEventListener("change", sync);
    sync();
  }

  var box = document.querySelector("[data-device-poll]");
  if (box) {
    var status = box.querySelector("[data-device-status]");
    var url = box.getAttribute("data-device-poll");
    var tick = function () {
      fetch(url, { credentials: "same-origin", headers: { Accept: "application/json" } })
        .then(function (r) { return r.json(); })
        .then(function (d) {
          status.textContent = d.message || "";
          if (d.state === "pending") { setTimeout(tick, 3000); return; }
          if (d.state === "done") status.classList.add("ok-text");
          else status.classList.add("err-text");
          setTimeout(function () { location.reload(); }, d.state === "done" ? 1200 : 3000);
        })
        .catch(function () { setTimeout(tick, 5000); });
    };
    setTimeout(tick, 3000);
  }
})();

// 改动对比里逐行写意见（仿 Claude Code 的 diff 行内评论）：点行号旁的 +，写好后攒在下面的表单里一起提交。
// 没提交的草稿存在本机浏览器里（按任务号），刷新不丢。
(function () {
  var form = document.querySelector("[data-lc-form]");
  var taskId = form ? form.getAttribute("data-task-id") : null;
  var KEY = "booksmith-lc-" + (taskId || "");
  if (!form) {
    // 任务已经不能再写意见（已打回/已合并），清掉可能残留的草稿
    var m = location.pathname.match(/\/tasks\/(\d+)$/);
    if (m) { try { localStorage.removeItem("booksmith-lc-" + m[1]); } catch (e) {} }
    return;
  }
  var input = form.querySelector("[data-lc-input]");
  var tray = form.querySelector("[data-lc-tray]");
  var listEl = form.querySelector("[data-lc-list]");
  var countEl = form.querySelector("[data-lc-count]");
  var items = [];
  try { items = JSON.parse(localStorage.getItem(KEY) || "[]") || []; } catch (e) { items = []; }

  function keyOf(c) { return c.file + "|" + c.side + "|" + c.line; }
  function save() {
    try { localStorage.setItem(KEY, JSON.stringify(items)); } catch (e) {}
    input.value = items.length ? JSON.stringify(items) : "";
    countEl.textContent = items.length;
    tray.hidden = !items.length;
    listEl.innerHTML = "";
    items.forEach(function (c) {
      var li = document.createElement("li");
      var where = document.createElement("span"); where.className = "mono";
      where.textContent = c.file + (c.side === "old" ? " 删掉的原第 " : " 第 ") + c.line + " 行：";
      var t = document.createElement("span"); t.textContent = c.comment;
      li.appendChild(where); li.appendChild(t);
      li.addEventListener("click", function () { var row = rowOf(c); if (row) { openFile(row); row.scrollIntoView({ block: "center" }); } });
      li.style.cursor = "pointer";
      listEl.appendChild(li);
    });
  }
  function rowOf(c) {
    var files = document.querySelectorAll("details.diff-file");
    for (var i = 0; i < files.length; i++) {
      if (files[i].getAttribute("data-path") !== c.file) continue;
      var r = files[i].querySelector('tr[data-side="' + c.side + '"][data-line="' + c.line + '"]');
      if (r) return r;
    }
    return null;
  }
  function openFile(row) { var d = row.closest("details"); if (d) d.open = true; }
  function quoteOf(row) {
    var code = row.querySelector("td.code");
    return code ? code.textContent.replace(/^[+\- ]/, "").trim().slice(0, 200) : "";
  }
  function infoOf(row) {
    return { file: row.closest("details").getAttribute("data-path"), side: row.getAttribute("data-side"),
             line: parseInt(row.getAttribute("data-line"), 10) };
  }
  function removeAfter(row) {
    var n = row.nextElementSibling;
    if (n && n.classList.contains("lc-row")) n.remove();
  }
  function cell(row) {
    var tr = document.createElement("tr"); tr.className = "lc-row";
    var td = document.createElement("td"); td.colSpan = 3; tr.appendChild(td);
    row.parentNode.insertBefore(tr, row.nextSibling);
    return td;
  }
  function showSaved(row, c) {
    removeAfter(row);
    var td = cell(row);
    var box = document.createElement("div"); box.className = "lc-saved";
    var badge = document.createElement("span"); badge.className = "lc-badge"; badge.textContent = "意见";
    var text = document.createElement("span"); text.className = "lc-text"; text.textContent = c.comment;
    var edit = document.createElement("button"); edit.type = "button"; edit.className = "lc-link"; edit.textContent = "改";
    var del = document.createElement("button"); del.type = "button"; del.className = "lc-link"; del.textContent = "删";
    edit.addEventListener("click", function () { showEditor(row, c.comment); });
    del.addEventListener("click", function () {
      items = items.filter(function (x) { return keyOf(x) !== keyOf(c); });
      removeAfter(row); save();
    });
    box.appendChild(badge); box.appendChild(text); box.appendChild(edit); box.appendChild(del);
    td.appendChild(box);
  }
  function showEditor(row, initial) {
    removeAfter(row);
    var info = infoOf(row);
    var td = cell(row);
    var box = document.createElement("div"); box.className = "lc-box";
    var ta = document.createElement("textarea");
    ta.placeholder = "这一行哪里不对、希望怎么改（Ctrl+Enter 添加）";
    ta.maxLength = 4000;
    ta.value = initial || "";
    var btns = document.createElement("div"); btns.className = "lc-btns";
    var ok = document.createElement("button"); ok.type = "button"; ok.className = "btn btn-primary"; ok.textContent = "添加意见";
    var cancel = document.createElement("button"); cancel.type = "button"; cancel.className = "btn"; cancel.textContent = "取消";
    var hint = document.createElement("span"); hint.className = "small muted";
    hint.textContent = (info.side === "old" ? "写在被删掉的原第 " : "写在第 ") + info.line + " 行";
    btns.appendChild(ok); btns.appendChild(cancel); btns.appendChild(hint);
    box.appendChild(ta); box.appendChild(btns); td.appendChild(box);
    var existing = items.filter(function (x) { return keyOf(x) === keyOf(info); })[0];
    var commit = function () {
      var text = ta.value.trim();
      if (!text) { ta.focus(); return; }
      var c = { file: info.file, side: info.side, line: info.line, quote: quoteOf(row), comment: text };
      items = items.filter(function (x) { return keyOf(x) !== keyOf(c); });
      items.push(c);
      save(); showSaved(row, c);
    };
    ok.addEventListener("click", commit);
    cancel.addEventListener("click", function () { if (existing) showSaved(row, existing); else removeAfter(row); });
    ta.addEventListener("keydown", function (e) {
      if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) { e.preventDefault(); commit(); }
      if (e.key === "Escape") { e.preventDefault(); cancel.click(); }
    });
    ta.focus();
  }

  document.addEventListener("click", function (e) {
    var b = e.target.closest ? e.target.closest(".lc-add") : null;
    if (!b) return;
    e.preventDefault();
    var row = b.closest("tr");
    var info = infoOf(row);
    var ex = items.filter(function (x) { return keyOf(x) === keyOf(info); })[0];
    showEditor(row, ex ? ex.comment : "");
  });

  // 恢复草稿
  items = items.filter(function (c) { var r = rowOf(c); if (r) showSaved(r, c); return !!r; });
  save();

  var fb = form.querySelector("textarea[name=feedback]");
  if (fb) fb.addEventListener("keydown", function (e) {
    if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) { e.preventDefault(); form.requestSubmit ? form.requestSubmit() : form.submit(); }
  });
  form.addEventListener("submit", function (e) {
    if (!items.length && !(fb && fb.value.trim())) {
      e.preventDefault();
      alert("先写意见：在上面的改动里逐行写，或者在这里写总体意见。");
      e.stopImmediatePropagation();
      return;
    }
    try { localStorage.removeItem(KEY); } catch (err) {}
  }, true);
})();
