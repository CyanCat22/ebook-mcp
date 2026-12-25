(function () {
  "use strict";

  const STORAGE_KEY = "weread-reader-messages-v1";
  const HISTORY_KEY = "weread-reader-command-history-v1";
  const THEME_KEY = "weread-reader-theme-v2";
  const ROLES_KEY = "weread-reader-roles-v1";
  const TITLE_KEY = "weread-reader-top-title-v1";
  const DEFAULT_TITLE = "微信读书阅读窗口";
  const MAX_MESSAGES = 160;
  const DEFAULT_ROLES = {
    user: { name: "我", avatar: "我" },
    assistant: { name: "微信读书", avatar: "读" },
  };
  const WELCOME_TEXT = "欢迎使用微信读书阅读窗口。这里不接 AI，只负责把你的微信读书书架和正文按聊天消息流的方式展示出来。\n\n先点左侧书架，或输入：\n打开 书名\n\n输入“帮助”查看全部文字命令。";

  const els = {
    sidebar: document.getElementById("sidebar"),
    shelfSearch: document.getElementById("shelfSearch"),
    shelfMeta: document.getElementById("shelfMeta"),
    bookList: document.getElementById("bookList"),
    currentTitle: document.getElementById("currentTitle"),
    currentSub: document.getElementById("currentSub"),
    messagesWrap: document.getElementById("messagesWrap"),
    messages: document.getElementById("messages"),
    composer: document.getElementById("composer"),
    commandInput: document.getElementById("commandInput"),
    sendBtn: document.getElementById("sendBtn"),
    themeToggle: document.getElementById("themeToggle"),
    roleBtn: document.getElementById("roleBtn"),
    roleModal: document.getElementById("roleModal"),
    roleClose: document.getElementById("roleClose"),
    topTitleInput: document.getElementById("topTitleInput"),
    roleUserName: document.getElementById("roleUserName"),
    roleUserAvatar: document.getElementById("roleUserAvatar"),
    roleAssistantName: document.getElementById("roleAssistantName"),
    roleAssistantAvatar: document.getElementById("roleAssistantAvatar"),
    roleReset: document.getElementById("roleReset"),
    roleSave: document.getElementById("roleSave"),
  };

  let messages = [];
  let shelfBooks = [];
  let currentBook = null;
  let renderStyle = "classic";
  let loading = false;
  let commandHistory = [];
  let historyIndex = -1;
  let loadingEl = null;
  let roles = { user: Object.assign({}, DEFAULT_ROLES.user), assistant: Object.assign({}, DEFAULT_ROLES.assistant) };
  let customTitle = DEFAULT_TITLE;

  function nowTime() {
    const d = new Date();
    return String(d.getHours()).padStart(2, "0") + ":" + String(d.getMinutes()).padStart(2, "0");
  }

  function escapeHtml(s) {
    return String(s).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }

  function inlineMd(line) {
    let s = escapeHtml(line);
    s = s.replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>");
    s = s.replace(/\*(.+?)\*/g, "<em>$1</em>");
    s = s.replace(/`([^`]+)`/g, "<code>$1</code>");
    return s;
  }

  function renderMarkdown(text) {
    const lines = String(text || "").replace(/\r\n/g, "\n").split("\n");
    const out = [];
    let para = [];
    let quote = [];
    let listType = null;
    let listItems = [];

    function flushPara() {
      if (para.length) {
        out.push("<p>" + para.map(inlineMd).join("<br>") + "</p>");
        para = [];
      }
    }
    function flushQuote() {
      if (quote.length) {
        out.push("<blockquote><p>" + quote.map(inlineMd).join("<br>") + "</p></blockquote>");
        quote = [];
      }
    }
    function flushList() {
      if (listType) {
        out.push("<" + listType + ">" + listItems.map(function (x) { return "<li>" + inlineMd(x) + "</li>"; }).join("") + "</" + listType + ">");
        listType = null;
        listItems = [];
      }
    }

    for (const raw of lines) {
      const t = raw.trim();
      if (!t) {
        flushPara();
        flushQuote();
        flushList();
        continue;
      }
      if (/^---+\s*$/.test(t)) {
        flushPara();
        flushQuote();
        flushList();
        out.push("<hr>");
        continue;
      }
      let m = t.match(/^(#{1,3})\s+(.*)$/);
      if (m) {
        flushPara();
        flushQuote();
        flushList();
        const level = m[1].length;
        out.push("<h" + level + ">" + inlineMd(m[2]) + "</h" + level + ">");
        continue;
      }
      m = t.match(/^>\s?(.*)$/);
      if (m) {
        flushPara();
        flushList();
        quote.push(m[1]);
        continue;
      }
      m = t.match(/^[-*]\s+(.*)$/);
      if (m) {
        flushPara();
        flushQuote();
        if (listType !== "ul") {
          flushList();
          listType = "ul";
        }
        listItems.push(m[1]);
        continue;
      }
      m = t.match(/^\d+\.\s+(.*)$/);
      if (m) {
        flushPara();
        flushQuote();
        if (listType !== "ol") {
          flushList();
          listType = "ol";
        }
        listItems.push(m[1]);
        continue;
      }
      flushQuote();
      flushList();
      para.push(t);
    }
    flushPara();
    flushQuote();
    flushList();
    return out.join("");
  }

  function saveMessages() {
    try {
      const sliced = messages.slice(-MAX_MESSAGES);
      localStorage.setItem(STORAGE_KEY, JSON.stringify(sliced));
    } catch (e) {}
  }

  function scrollToBottom(instant) {
    requestAnimationFrame(function () {
      const target = els.messagesWrap;
      if (!target) return;
      target.scrollTo({ top: target.scrollHeight, behavior: instant ? "auto" : "smooth" });
    });
  }

  function loadRoles() {
    roles = {
      user: Object.assign({}, DEFAULT_ROLES.user),
      assistant: Object.assign({}, DEFAULT_ROLES.assistant),
    };
    try {
      const raw = localStorage.getItem(ROLES_KEY);
      if (raw) {
        const parsed = JSON.parse(raw);
        if (parsed && typeof parsed === "object") {
          for (const key of ["user", "assistant"]) {
            if (parsed[key] && typeof parsed[key] === "object") {
              if (typeof parsed[key].name === "string" && parsed[key].name.trim()) roles[key].name = parsed[key].name.trim().slice(0, 20);
              if (typeof parsed[key].avatar === "string" && parsed[key].avatar.trim()) roles[key].avatar = parsed[key].avatar.trim();
            }
          }
        }
      }
    } catch (e) {}
  }

  function saveRoles() {
    try { localStorage.setItem(ROLES_KEY, JSON.stringify(roles)); } catch (e) {}
  }

  function loadTitle() {
    customTitle = DEFAULT_TITLE;
    try {
      const raw = localStorage.getItem(TITLE_KEY);
      if (raw && raw.trim()) customTitle = raw.trim().slice(0, 40);
    } catch (e) {}
  }

  function saveTitle(value) {
    const v = String(value || "").trim().slice(0, 40);
    customTitle = v || DEFAULT_TITLE;
    try { localStorage.setItem(TITLE_KEY, customTitle); } catch (e) {}
  }

  function fillRoleModal() {
    els.topTitleInput.value = customTitle;
    els.roleUserName.value = roles.user.name;
    els.roleUserAvatar.value = roles.user.avatar;
    els.roleAssistantName.value = roles.assistant.name;
    els.roleAssistantAvatar.value = roles.assistant.avatar;
  }

  function openRoleModal() {
    fillRoleModal();
    els.roleModal.hidden = false;
    els.roleUserName.focus();
  }

  function closeRoleModal() {
    els.roleModal.hidden = true;
  }

  function saveRoleModal() {
    const titleValue = (els.topTitleInput.value || "").trim();
    const uName = (els.roleUserName.value || "").trim();
    const uAvatar = (els.roleUserAvatar.value || "").trim();
    const aName = (els.roleAssistantName.value || "").trim();
    const aAvatar = (els.roleAssistantAvatar.value || "").trim();
    saveTitle(titleValue);
    roles.user.name = (uName || DEFAULT_ROLES.user.name).slice(0, 20);
    roles.user.avatar = uAvatar || DEFAULT_ROLES.user.avatar;
    roles.assistant.name = (aName || DEFAULT_ROLES.assistant.name).slice(0, 20);
    roles.assistant.avatar = aAvatar || DEFAULT_ROLES.assistant.avatar;
    saveRoles();
    closeRoleModal();
    updateHeader();
    renderMessages();
  }

  function resetRoles() {
    saveTitle(DEFAULT_TITLE);
    roles.user = Object.assign({}, DEFAULT_ROLES.user);
    roles.assistant = Object.assign({}, DEFAULT_ROLES.assistant);
    saveRoles();
    fillRoleModal();
    updateHeader();
    renderMessages();
  }

  function renderAvatar(el, roleKey) {
    el.textContent = "";
    const avatar = (roles[roleKey] && roles[roleKey].avatar) || DEFAULT_ROLES[roleKey].avatar;
    if (/^(https?:\/\/|data:image\/)/i.test(avatar)) {
      const img = document.createElement("img");
      img.src = avatar;
      img.alt = "";
      img.onerror = function () {
        el.textContent = Array.from(roles[roleKey].name || DEFAULT_ROLES[roleKey].name)[0] || "读";
      };
      el.appendChild(img);
    } else {
      el.textContent = Array.from(avatar).slice(0, 2).join("");
    }
  }

  function buildAssistantMessage(msg) {
    const row = document.createElement("div");
    row.className = "msg assistant";
    if (msg.error) row.classList.add("error-row");

    const avatar = document.createElement("div");
    avatar.className = "avatar";
    renderAvatar(avatar, "assistant");

    const main = document.createElement("div");
    main.className = "assistant-main";

    const roleRow = document.createElement("div");
    roleRow.className = "role-row";
    const roleName = document.createElement("span");
    roleName.className = "role-name";
    roleName.textContent = roles.assistant.name || DEFAULT_ROLES.assistant.name;
    roleRow.appendChild(roleName);
    if (msg.time) {
      const stamp = document.createElement("span");
      stamp.className = "stamp";
      stamp.textContent = msg.time;
      roleRow.appendChild(stamp);
    }

    const bubble = document.createElement("div");
    bubble.className = "bubble";
    if (msg.error) bubble.classList.add("error");
    if (msg.welcome) bubble.classList.add("welcome");
    if (msg.style === "markdown" && !msg.welcome) {
      bubble.classList.add("md-body");
      bubble.innerHTML = renderMarkdown(msg.text || "");
    } else {
      bubble.classList.add("plain");
      bubble.textContent = msg.text || "";
    }

    main.appendChild(roleRow);
    main.appendChild(bubble);
    row.appendChild(avatar);
    row.appendChild(main);
    return row;
  }

  function buildUserMessage(msg) {
    const row = document.createElement("div");
    row.className = "msg user";

    const main = document.createElement("div");
    main.className = "user-main";

    const roleRow = document.createElement("div");
    roleRow.className = "role-row";
    const roleName = document.createElement("span");
    roleName.className = "role-name";
    roleName.textContent = roles.user.name || DEFAULT_ROLES.user.name;
    roleRow.appendChild(roleName);
    if (msg.time) {
      const stamp = document.createElement("span");
      stamp.className = "stamp";
      stamp.textContent = msg.time;
      roleRow.appendChild(stamp);
    }

    const bubble = document.createElement("div");
    bubble.className = "bubble";
    bubble.textContent = msg.text || "";

    main.appendChild(roleRow);
    main.appendChild(bubble);

    const avatar = document.createElement("div");
    avatar.className = "avatar";
    renderAvatar(avatar, "user");

    row.appendChild(main);
    row.appendChild(avatar);
    return row;
  }

  function renderMessages() {
    els.messages.innerHTML = "";
    for (const msg of messages) {
      els.messages.appendChild(msg.role === "user" ? buildUserMessage(msg) : buildAssistantMessage(msg));
    }
    scrollToBottom(true);
  }

  function addMessage(role, text, opts) {
    opts = opts || {};
    const msg = {
      role: role,
      text: text || "",
      time: nowTime(),
      style: opts.style || (role === "assistant" ? renderStyle : "plain"),
      error: !!opts.error,
      welcome: !!opts.welcome,
    };
    if (opts.persist !== false) {
      messages.push(msg);
      saveMessages();
    }
    els.messages.appendChild(role === "user" ? buildUserMessage(msg) : buildAssistantMessage(msg));
    scrollToBottom(false);
    return msg;
  }

  function addWelcome() {
    const msg = {
      role: "assistant",
      text: WELCOME_TEXT,
      time: nowTime(),
      style: "plain",
      welcome: true,
      error: false,
    };
    messages.push(msg);
    saveMessages();
    els.messages.appendChild(buildAssistantMessage(msg));
  }

  function loadMessages() {
    messages = [];
    try {
      const raw = localStorage.getItem(STORAGE_KEY);
      if (raw) {
        const parsed = JSON.parse(raw);
        if (Array.isArray(parsed)) messages = parsed.filter(function (m) { return m && (m.role === "user" || m.role === "assistant"); });
      }
    } catch (e) {}
    if (!messages.length) addWelcome();
    else renderMessages();
  }

  function clearMessages() {
    messages = [];
    try { localStorage.removeItem(STORAGE_KEY); } catch (e) {}
    els.messages.innerHTML = "";
    addWelcome();
    scrollToBottom(true);
  }

  function showLoading() {
    hideLoading();
    const row = document.createElement("div");
    row.className = "msg assistant loading";
    const avatar = document.createElement("div");
    avatar.className = "avatar";
    renderAvatar(avatar, "assistant");
    const main = document.createElement("div");
    main.className = "assistant-main";
    const roleRow = document.createElement("div");
    roleRow.className = "role-row";
    const roleName = document.createElement("span");
    roleName.className = "role-name";
    roleName.textContent = roles.assistant.name || DEFAULT_ROLES.assistant.name;
    roleRow.appendChild(roleName);
    const bubble = document.createElement("div");
    bubble.className = "bubble plain";
    bubble.innerHTML = '<span class="typing"><i></i><i></i><i></i></span>';
    main.appendChild(roleRow);
    main.appendChild(bubble);
    row.appendChild(avatar);
    row.appendChild(main);
    els.messages.appendChild(row);
    loadingEl = row;
    scrollToBottom(false);
  }

  function hideLoading() {
    if (loadingEl && loadingEl.parentNode) loadingEl.parentNode.removeChild(loadingEl);
    loadingEl = null;
  }

  function setLoading(v) {
    loading = !!v;
    els.sendBtn.disabled = loading;
    els.commandInput.disabled = false;
  }

  function updateHeader() {
    els.currentTitle.textContent = customTitle || DEFAULT_TITLE;
    els.currentTitle.title = "点击修改顶栏标题";
    if (currentBook) {
      const item = shelfBooks.find(function (b) { return b.bookId === currentBook.bookId; });
      const parts = [];
      if (item) parts.push("已读 " + (item.progress || 0) + "%");
      parts.push("渲染 " + renderStyle);
      els.currentSub.textContent = parts.join(" · ");
    } else {
      els.currentSub.textContent = "输入文字命令开始阅读 · 渲染 " + renderStyle;
    }
    document.title = customTitle || DEFAULT_TITLE;
  }

  function renderShelf() {
    const q = (els.shelfSearch.value || "").trim().toLowerCase();
    const filtered = shelfBooks.filter(function (b) {
      if (!q) return true;
      return ((b.title || "") + " " + (b.author || "") + " " + (b.bookId || "")).toLowerCase().indexOf(q) >= 0;
    });
    els.bookList.innerHTML = "";
    els.shelfMeta.textContent = q
      ? "筛选到 " + filtered.length + " / " + shelfBooks.length + " 本"
      : "共 " + shelfBooks.length + " 本 · 按最近阅读排序";

    if (!filtered.length) {
      const div = document.createElement("div");
      div.className = "empty-shelf";
      div.textContent = q ? "没有匹配的书。" : "书架为空，或暂时无法读取微信读书书架。";
      els.bookList.appendChild(div);
      return;
    }
    for (const b of filtered) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "book-item" + (currentBook && currentBook.bookId === b.bookId ? " active" : "");
      btn.title = b.title + (b.author ? " · " + b.author : "");
      const title = document.createElement("div");
      title.className = "book-title";
      title.textContent = b.title || b.bookId;
      const meta = document.createElement("div");
      meta.className = "book-meta";
      const author = document.createElement("span");
      author.className = "book-author";
      author.textContent = b.author || "未知作者";
      const pct = document.createElement("span");
      pct.textContent = (b.format || "") + " · " + (b.progress || 0) + "%";
      meta.appendChild(author);
      meta.appendChild(pct);
      btn.appendChild(title);
      btn.appendChild(meta);
      if ((b.progress || 0) > 0) {
        const bar = document.createElement("div");
        bar.className = "book-progress";
        const fill = document.createElement("span");
        fill.style.width = Math.min(100, Math.max(0, Number(b.progress) || 0)) + "%";
        bar.appendChild(fill);
        btn.appendChild(bar);
      }
      btn.addEventListener("click", function () {
        if (loading) return;
        sendCommand("打开 " + (b.title || b.bookId));
      });
      els.bookList.appendChild(btn);
    }
  }

  function applyCurrentBook(book) {
    if (!book) return;
    currentBook = book;
    updateHeader();
    renderShelf();
  }

  async function loadShelf() {
    try {
      const resp = await fetch("/api/shelf", { cache: "no-store" });
      const data = await resp.json();
      if (data.renderStyle) renderStyle = data.renderStyle;
      if (!data.ok) {
        els.shelfMeta.textContent = "书架读取失败";
        shelfBooks = [];
        renderShelf();
        updateHeader();
        return;
      }
      shelfBooks = data.books || [];
      currentBook = data.currentBook || currentBook;
      renderShelf();
      updateHeader();
    } catch (e) {
      els.shelfMeta.textContent = "无法连接本地服务";
      renderShelf();
      updateHeader();
    }
  }

  function pushHistory(cmd) {
    commandHistory = commandHistory.filter(function (c) { return c !== cmd; });
    commandHistory.push(cmd);
    if (commandHistory.length > 80) commandHistory = commandHistory.slice(-80);
    historyIndex = -1;
    try { localStorage.setItem(HISTORY_KEY, JSON.stringify(commandHistory)); } catch (e) {}
  }

  function loadHistory() {
    try {
      const raw = localStorage.getItem(HISTORY_KEY);
      if (raw) {
        const arr = JSON.parse(raw);
        if (Array.isArray(arr)) commandHistory = arr.filter(function (x) { return typeof x === "string"; });
      }
    } catch (e) {}
  }

  async function sendCommand(text) {
    const cmd = String(text || "").trim();
    if (!cmd || loading) return;
    pushHistory(cmd);
    addMessage("user", cmd, { persist: true });
    els.commandInput.value = "";
    setLoading(true);
    showLoading();
    try {
      const resp = await fetch("/api/command", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ command: cmd }),
      });
      const data = await resp.json();
      hideLoading();
      if (data.clear) {
        clearMessages();
        return;
      }
      if (data.renderStyle) renderStyle = data.renderStyle;
      if (data.currentBook) applyCurrentBook(data.currentBook);
      else updateHeader();
      addMessage("assistant", data.text || "（无返回内容）", {
        style: data.renderStyle || "classic",
        error: !data.ok,
        persist: true,
      });
      if (data.ok) setTimeout(loadShelf, 500);
    } catch (e) {
      hideLoading();
      addMessage("assistant", "无法连接本地阅读服务。请确认项目脚本正在运行（127.0.0.1:8765）。", { error: true });
    } finally {
      setLoading(false);
      els.commandInput.focus();
    }
  }

  function initTheme() {
    let theme = "light";
    try { theme = localStorage.getItem(THEME_KEY) || "light"; } catch (e) {}
    setTheme(theme === "dark" ? "dark" : "light");
    els.themeToggle.addEventListener("click", function () {
      const next = document.documentElement.dataset.theme === "light" ? "dark" : "light";
      setTheme(next);
      try { localStorage.setItem(THEME_KEY, next); } catch (e) {}
    });
  }

  function setTheme(theme) {
    document.documentElement.dataset.theme = theme;
    els.themeToggle.textContent = theme === "light" ? "深色" : "浅色";
  }

  function init() {
    initTheme();
    loadTitle();
    loadRoles();
    loadHistory();
    loadMessages();
    loadShelf();
    els.currentTitle.addEventListener("click", openRoleModal);
    els.roleBtn.addEventListener("click", openRoleModal);
    els.roleClose.addEventListener("click", closeRoleModal);
    els.roleSave.addEventListener("click", saveRoleModal);
    els.roleReset.addEventListener("click", resetRoles);
    els.roleModal.addEventListener("click", function (ev) {
      if (ev.target === els.roleModal) closeRoleModal();
    });
    document.addEventListener("keydown", function (ev) {
      if (ev.key === "Escape" && !els.roleModal.hidden) closeRoleModal();
    });
    els.composer.addEventListener("submit", function (ev) {
      ev.preventDefault();
      sendCommand(els.commandInput.value);
    });
    els.shelfSearch.addEventListener("input", renderShelf);
    els.commandInput.addEventListener("keydown", function (ev) {
      if (ev.key === "ArrowUp" && commandHistory.length && els.commandInput.value.trim() === "") {
        ev.preventDefault();
        if (historyIndex < 0) historyIndex = commandHistory.length;
        historyIndex = Math.max(0, historyIndex - 1);
        els.commandInput.value = commandHistory[historyIndex] || "";
        return;
      }
      if (ev.key === "ArrowDown" && historyIndex >= 0) {
        ev.preventDefault();
        historyIndex += 1;
        if (historyIndex >= commandHistory.length) {
          historyIndex = -1;
          els.commandInput.value = "";
        } else {
          els.commandInput.value = commandHistory[historyIndex] || "";
        }
      }
    });
    updateHeader();
  }

  init();
})();
