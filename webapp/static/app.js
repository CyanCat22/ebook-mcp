(function () {
  "use strict";

  const STORAGE_KEY = "weread-reader-messages-v1";
  const THREADS_KEY = "weread-reader-threads-v2";
  const HISTORY_KEY = "weread-reader-command-history-v1";
  const THEME_KEY = "weread-reader-theme-v2";
  const ROLES_KEY = "weread-reader-roles-v1";
  const TITLE_KEY = "weread-reader-top-title-v1";
  const SHELF_SOURCE_KEY = "weread-reader-shelf-source-v1";
  const DEFAULT_TITLE = "微信读书阅读窗口";
  const HEARTBEAT_INTERVAL_MS = 30000;
  const HEARTBEAT_IDLE_MS = 120000;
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
    importBtn: document.getElementById("importBtn"),
    fileInput: document.getElementById("fileInput"),
    sourceTabs: document.getElementById("sourceTabs"),
    currentTitle: document.getElementById("currentTitle"),
    currentSub: document.getElementById("currentSub"),
    alertBanner: document.getElementById("alertBanner"),
    alertText: document.getElementById("alertText"),
    alertClose: document.getElementById("alertClose"),
    messagesWrap: document.getElementById("messagesWrap"),
    messages: document.getElementById("messages"),
    composer: document.getElementById("composer"),
    commandInput: document.getElementById("commandInput"),
    sendBtn: document.getElementById("sendBtn"),
    btnPrevChapter: document.getElementById("btnPrevChapter"),
    btnPrevPage: document.getElementById("btnPrevPage"),
    btnNextPage: document.getElementById("btnNextPage"),
    btnNextChapter: document.getElementById("btnNextChapter"),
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
  let threads = {};
  let legacyMessages = [];
  let activeBookId = null;
  let shelfSource = "all";
  let shelfBooks = [];
  let currentBook = null;
  let renderStyle = "classic";
  let loading = false;
  let commandHistory = [];
  let historyIndex = -1;
  let loadingEl = null;
  let roles = { user: Object.assign({}, DEFAULT_ROLES.user), assistant: Object.assign({}, DEFAULT_ROLES.assistant) };
  let customTitle = DEFAULT_TITLE;
  let dismissedAlertKey = "";
  let activeMs = 0;
  let lastActiveTick = Date.now();
  let lastUserActivity = Date.now();
  let heartbeatInFlight = false;

  function showBanner(text, type, force) {
    if (!text) return;
    const key = (type || "warning") + "|" + text;
    if (!force && dismissedAlertKey === key) return;
    els.alertText.textContent = text;
    els.alertText.title = text;
    els.alertBanner.className = "alert-banner " + (type || "sync");
    els.alertBanner.dataset.key = key;
    els.alertBanner.hidden = false;
  }

  function hideBanner() {
    els.alertBanner.hidden = true;
  }

  function bannerFromShelfData(data) {
    const messages = [];
    let type = "";
    if (data.warning) {
      const isAuth = data.warningType === "auth";
      messages.push((isAuth ? "登录已失效：" : "书架同步异常（已使用本地缓存）：") + data.warning);
      type = isAuth ? "auth" : "shelf";
    }
    if (data.syncError) {
      messages.push("进度同步失败：" + data.syncError);
      if (!type) type = "sync";
    }
    if (messages.length) {
      showBanner(messages.join("；"), type || "sync");
    } else {
      dismissedAlertKey = "";
      hideBanner();
    }
  }

  function renderShelfSkeleton() {
    els.shelfMeta.textContent = "正在读取书架...";
    els.bookList.innerHTML = "";
    for (let i = 0; i < 8; i++) {
      const item = document.createElement("div");
      item.className = "book-skeleton";
      item.innerHTML = '<div class="sk-line sk-title"></div><div class="sk-line sk-meta"></div><div class="sk-line sk-bar"></div>';
      els.bookList.appendChild(item);
    }
  }

  function updateQuickActions() {
    const disabled = loading || !currentBook;
    if (els.btnPrevChapter) els.btnPrevChapter.disabled = disabled;
    if (els.btnPrevPage) els.btnPrevPage.disabled = disabled;
    if (els.btnNextPage) els.btnNextPage.disabled = disabled;
    if (els.btnNextChapter) els.btnNextChapter.disabled = disabled;
  }

  function markUserActivity() {
    lastUserActivity = Date.now();
  }

  function accumulateActive() {
    const now = Date.now();
    const dt = Math.max(0, Math.min(now - lastActiveTick, 2000));
    lastActiveTick = now;
    if (!activeBookId || isLocalKey(activeBookId)) {
      activeMs = 0;
      return;
    }
    if (document.visibilityState === "visible" && now - lastUserActivity < HEARTBEAT_IDLE_MS) {
      activeMs += dt;
    }
  }

  function resetActiveClock() {
    activeMs = 0;
    lastActiveTick = Date.now();
    lastUserActivity = Date.now();
  }

  async function flushHeartbeat(useKeepalive) {
    accumulateActive();
    if (heartbeatInFlight || !activeBookId || isLocalKey(activeBookId)) return;
    const secs = Math.floor(activeMs / 1000);
    if (secs < 1) return;
    const bookId = activeBookId;
    heartbeatInFlight = true;
    activeMs -= secs * 1000;
    try {
      const resp = await fetch("/api/heartbeat", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ bookId: bookId, seconds: secs }),
        keepalive: !!useKeepalive,
      });
      const data = await resp.json();
      if (!data.ok) {
        if (data.errorType === "auth") {
          showBanner("登录已失效：" + (data.error || "请重新刷新微信读书 Cookie"), "auth");
        } else {
          showBanner("阅读时长同步失败：" + (data.error || data.syncError || "未知错误"), "sync");
        }
      }
    } catch (e) {
      if (activeBookId === bookId) activeMs += secs * 1000;
    } finally {
      heartbeatInFlight = false;
    }
  }

  function nowTime() {
    const d = new Date();
    return String(d.getHours()).padStart(2, "0") + ":" + String(d.getMinutes()).padStart(2, "0");
  }

  function bookKey(book) {
    if (!book) return "";
    if (book.threadKey) return String(book.threadKey);
    if (book.source === "local") return "local:" + (book.bookId || "");
    return String(book.bookId || "");
  }

  function isLocalKey(key) {
    return typeof key === "string" && key.indexOf("local:") === 0;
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

  function saveThreads() {
    try {
      const saved = {};
      for (const key of Object.keys(threads)) {
        const arr = threads[key];
        if (Array.isArray(arr) && arr.length) saved[key] = arr.slice(-MAX_MESSAGES);
      }
      localStorage.setItem(THREADS_KEY, JSON.stringify(saved));
    } catch (e) {}
  }

  function saveMessages() {
    if (!activeBookId) return;
    threads[activeBookId] = messages.slice(-MAX_MESSAGES);
    saveThreads();
  }

  function threadFor(bookId) {
    if (!threads[bookId]) threads[bookId] = [];
    return threads[bookId];
  }

  function migrateLegacyFor(book) {
    if (!legacyMessages.length) return;
    const key = bookKey(book);
    if (key) {
      if (!threads[key] || !threads[key].length) {
        threads[key] = legacyMessages.slice(-MAX_MESSAGES);
        saveThreads();
      }
    }
    legacyMessages = [];
    try { localStorage.removeItem(STORAGE_KEY); } catch (e) {}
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
    if (!messages.length) {
      addWelcome();
      scrollToBottom(true);
      return;
    }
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
    els.messages.appendChild(buildAssistantMessage(msg));
  }

  function loadThreads() {
    threads = {};
    legacyMessages = [];
    try {
      const raw = localStorage.getItem(THREADS_KEY);
      if (raw) {
        const parsed = JSON.parse(raw);
        if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
          for (const key of Object.keys(parsed)) {
            if (Array.isArray(parsed[key])) {
              threads[key] = parsed[key].filter(function (m) { return m && (m.role === "user" || m.role === "assistant"); });
            }
          }
        }
      }
    } catch (e) {}
    try {
      const rawOld = localStorage.getItem(STORAGE_KEY);
      if (rawOld) {
        const arr = JSON.parse(rawOld);
        if (Array.isArray(arr)) {
          legacyMessages = arr.filter(function (m) { return m && (m.role === "user" || m.role === "assistant") && !m.welcome; });
        }
      }
    } catch (e) {}
  }

  function clearMessages() {
    if (activeBookId) {
      threads[activeBookId] = [];
      saveThreads();
    }
    messages = activeBookId ? threads[activeBookId] : [];
    try { localStorage.removeItem(STORAGE_KEY); } catch (e) {}
    renderMessages();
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
    updateQuickActions();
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
    updateQuickActions();
  }

  function updateSourceTabs() {
    if (!els.sourceTabs) return;
    Array.from(els.sourceTabs.querySelectorAll(".source-tab")).forEach(function (btn) {
      btn.classList.toggle("active", btn.dataset.source === shelfSource);
    });
  }

  function loadShelfSource() {
    shelfSource = "all";
    try {
      const v = localStorage.getItem(SHELF_SOURCE_KEY);
      if (v === "all" || v === "weread" || v === "local") shelfSource = v;
    } catch (e) {}
    updateSourceTabs();
  }

  function renderShelf() {
    const q = (els.shelfSearch.value || "").trim().toLowerCase();
    const filtered = shelfBooks.filter(function (b) {
      if (shelfSource !== "all" && b.source !== shelfSource) return false;
      if (!q) return true;
      return ((b.title || "") + " " + (b.author || "") + " " + (b.bookId || "")).toLowerCase().indexOf(q) >= 0;
    });
    els.bookList.innerHTML = "";
    const localAll = shelfBooks.filter(function (b) { return b.source === "local"; }).length;
    const weAll = shelfBooks.length - localAll;
    els.shelfMeta.textContent = (q || shelfSource !== "all")
      ? "筛选到 " + filtered.length + " / " + shelfBooks.length + " 本（本地 " + localAll + " · 微信 " + weAll + "）"
      : "共 " + shelfBooks.length + " 本（本地 " + localAll + " · 微信 " + weAll + "）";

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
      btn.className = "book-item" + (currentBook && bookKey(currentBook) === bookKey(b) ? " active" : "");
      btn.title = b.title + (b.author ? " · " + b.author : "") + " · 点击进入本书聊天框";
      const title = document.createElement("div");
      title.className = "book-title";
      title.textContent = b.title || b.bookId;
      const meta = document.createElement("div");
      meta.className = "book-meta";
      const author = document.createElement("span");
      author.className = "book-author";
      author.textContent = b.author || "未知作者";
      const pct = document.createElement("span");
      pct.className = "book-source " + (b.source || "weread");
      pct.textContent = (b.source === "local" ? "本地" : "微信") + " · " + (b.format || "") + " · " + (b.progress || 0) + "%";
      meta.appendChild(author);
      meta.appendChild(pct);
      btn.appendChild(title);
      btn.appendChild(meta);
      btn.addEventListener("click", function () {
        if (loading) return;
        switchBook(b);
      });
      els.bookList.appendChild(btn);
    }
  }

  function applyCommandBanner(data) {
    if (!data.ok) {
      if (data.errorType === "auth") {
        showBanner("登录已失效：" + (data.text || "请重新刷新微信读书 Cookie"), "auth");
      } else if (data.errorType === "sync") {
        showBanner("进度同步失败：" + (data.text || "未知错误"), "sync");
      }
      if (data.syncError && data.errorType !== "auth") {
        showBanner("进度同步失败：" + data.syncError, "sync");
      }
    } else if (data.syncError) {
      showBanner("进度同步失败：" + data.syncError, "sync");
    } else {
      dismissedAlertKey = "";
      hideBanner();
    }
  }

  function applyCurrentBook(book) {
    if (!book) return;
    currentBook = book;
    updateHeader();
    renderShelf();
  }

  async function activateBook(book, opts) {
    opts = opts || {};
    if (!book || !book.bookId) return;
    const alreadyLoading = !!opts.alreadyLoading;
    const key = bookKey(book);
    if (activeBookId && activeBookId !== key) saveMessages();
    currentBook = book;
    activeBookId = key;
    resetActiveClock();
    migrateLegacyFor(book);
    updateHeader();
    renderShelf();
    messages = threadFor(key);
    if (messages.length) {
      renderMessages();
      if (!alreadyLoading) setLoading(false);
      return;
    }
    els.messages.innerHTML = "";
    if (!opts.autoFetch) {
      renderMessages();
      if (!alreadyLoading) setLoading(false);
      return;
    }
    if (!alreadyLoading) setLoading(true);
    showLoading();
    try {
      const resp = await fetch("/api/command", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ command: "当前页" }),
      });
      const data = await resp.json();
      hideLoading();
      if (activeBookId !== key) return;
      if (data.renderStyle) renderStyle = data.renderStyle;
      if (data.currentBook) currentBook = data.currentBook;
      applyCommandBanner(data);
      addMessage("assistant", data.text || "（无返回内容）", {
        style: data.renderStyle || "classic",
        error: !data.ok,
        persist: true,
      });
      updateHeader();
      renderShelf();
      if (data.ok) setTimeout(function () { loadShelf(false); }, 500);
    } catch (e) {
      hideLoading();
      if (activeBookId === key) {
        addMessage("assistant", "无法连接本地阅读服务。请确认项目脚本正在运行（127.0.0.1:8765）。", { error: true, persist: true });
      }
    } finally {
      if (!alreadyLoading) setLoading(false);
    }
  }

  async function switchBook(book) {
    if (loading || !book) return;
    if (activeBookId === bookKey(book)) {
      els.commandInput.focus();
      return;
    }
    if (activeBookId) saveMessages();
    if (activeBookId) await flushHeartbeat(false);
    setLoading(true);
    try {
      const resp = await fetch("/api/select", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ bookId: book.bookId, source: book.source || "weread" }),
      });
      const data = await resp.json();
      if (!data.ok) {
        showBanner("无法进入该书：" + (data.text || "未知错误"), data.errorType === "auth" ? "auth" : "shelf");
        setLoading(false);
        return;
      }
      if (data.renderStyle) renderStyle = data.renderStyle;
      await activateBook(data.currentBook || book, { autoFetch: true, alreadyLoading: true });
    } catch (e) {
      showBanner("无法连接本地阅读服务，请确认服务正在运行（127.0.0.1:8765）", "shelf");
    } finally {
      setLoading(false);
      updateQuickActions();
      els.commandInput.focus();
    }
  }

async function importFiles(files) {
    const list = Array.from(files || []);
    if (!list.length) return;
    const allowed = /\.(txt|epub|md|markdown|html|htm)$/i;
    const lines = [];
    let failed = 0;
    for (const file of list) {
      if (!allowed.test(file.name)) {
        lines.push("跳过 " + file.name + "：暂只支持 txt / epub / md / html");
        failed += 1;
        continue;
      }
      try {
        const resp = await fetch("/api/import", {
          method: "POST",
          headers: {
            "X-Filename": encodeURIComponent(file.name),
            "Content-Type": "application/octet-stream",
          },
          body: file,
        });
        const data = await resp.json();
        if (data.ok) {
          if (data.skipped) lines.push("跳过导入：" + data.title + "（文件已存在且内容相同）");
          else lines.push("已导入本地图书：" + data.title + "（编号 " + data.bookId + "）");
        } else {
          failed += 1;
          lines.push("导入失败 " + file.name + "：" + (data.text || "未知错误"));
        }
      } catch (e) {
        failed += 1;
        lines.push("导入失败 " + file.name + "：无法连接本地服务");
      }
    }
    if (lines.length) {
      const msg = lines.join("\n");
      if (activeBookId) addMessage("assistant", msg, { style: "plain", error: failed === list.length });
      else {
        els.messages.appendChild(buildAssistantMessage({
          role: "assistant", text: msg, time: nowTime(), style: "plain", error: failed === list.length,
        }));
      }
    }
    await loadShelf(false);
  }

  async function loadShelf(showSkeleton) {
    if (showSkeleton) renderShelfSkeleton();
    try {
      const resp = await fetch("/api/shelf", { cache: "no-store" });
      const data = await resp.json();
      if (data.renderStyle) renderStyle = data.renderStyle;
      if (!data.ok) {
        const et = data.errorType === "auth" ? "auth" : "shelf";
        const prefix = et === "auth" ? "登录已失效：" : "书架读取失败：";
        showBanner(prefix + (data.error || "未知错误"), et);
        if (data.syncError) showBanner(prefix + (data.error || "未知错误") + "；进度同步失败：" + data.syncError, et);
        els.shelfMeta.textContent = et === "auth" ? "登录已失效" : "书架读取失败";
        shelfBooks = [];
        renderShelf();
        updateHeader();
        return;
      }
      bannerFromShelfData(data);
      shelfBooks = data.books || [];
      const serverBook = data.currentBook && data.currentBook.bookId ? data.currentBook : null;
      if (serverBook) {
        if (!activeBookId || activeBookId !== bookKey(serverBook)) {
          migrateLegacyFor(serverBook);
          await activateBook(serverBook, { autoFetch: true });
        } else {
          currentBook = serverBook;
          updateHeader();
          renderShelf();
        }
      } else {
        if (activeBookId) saveMessages();
        activeBookId = null;
        currentBook = null;
        messages = [];
        renderShelf();
        updateHeader();
        renderMessages();
      }
    } catch (e) {
      showBanner("无法连接本地阅读服务，请确认服务正在运行（127.0.0.1:8765）", "shelf");
      els.shelfMeta.textContent = "无法连接本地服务";
      shelfBooks = [];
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
    if (/^(?:打开|读)(?:\s|$)/.test(cmd)) {
      await flushHeartbeat(false);
    }
    const beforeBookId = activeBookId;
    const userMsg = addMessage("user", cmd, { persist: true });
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
      const newBook = data.currentBook && data.currentBook.bookId ? data.currentBook : null;
      const newKey = bookKey(newBook);
      const bookChanged = !!(newBook && newKey && newKey !== beforeBookId);
      if (bookChanged) {
        if (messages.length && messages[messages.length - 1] === userMsg) {
          messages.pop();
          if (beforeBookId) saveMessages();
        }
        activeBookId = newKey;
        currentBook = newBook;
        resetActiveClock();
        migrateLegacyFor(newBook);
        messages = threadFor(newKey);
        messages.push(userMsg);
        saveMessages();
        renderMessages();
        updateHeader();
        renderShelf();
        applyCommandBanner(data);
        addMessage("assistant", data.text || "（无返回内容）", {
          style: data.renderStyle || "classic",
          error: !data.ok,
          persist: true,
        });
        if (data.ok) setTimeout(function () { loadShelf(false); }, 500);
        return;
      }
      if (newBook) {
        currentBook = newBook;
        updateHeader();
        renderShelf();
      } else {
        updateHeader();
      }
      applyCommandBanner(data);
      addMessage("assistant", data.text || "（无返回内容）", {
        style: data.renderStyle || "classic",
        error: !data.ok,
        persist: true,
      });
      if (data.ok) setTimeout(function () { loadShelf(false); }, 500);
    } catch (e) {
      hideLoading();
      addMessage("assistant", "无法连接本地阅读服务。请确认项目脚本正在运行（127.0.0.1:8765）。", { error: true, persist: true });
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
    loadThreads();
    messages = [];
    renderMessages();
    loadShelf(true);
    els.currentTitle.addEventListener("click", openRoleModal);
    els.roleBtn.addEventListener("click", openRoleModal);
    els.alertClose.addEventListener("click", function () {
      dismissedAlertKey = els.alertBanner.dataset.key || "";
      hideBanner();
    });
    els.btnPrevChapter.addEventListener("click", function () { sendCommand("上一章"); });
    els.btnPrevPage.addEventListener("click", function () { sendCommand("上一页"); });
    els.btnNextPage.addEventListener("click", function () { sendCommand("下一页"); });
    els.btnNextChapter.addEventListener("click", function () { sendCommand("下一章"); });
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
    loadShelfSource();
    els.importBtn.addEventListener("click", function () { els.fileInput.click(); });
    els.fileInput.addEventListener("change", function () {
      importFiles(els.fileInput.files);
      els.fileInput.value = "";
    });
    els.sourceTabs.addEventListener("click", function (ev) {
      const btn = ev.target.closest ? ev.target.closest(".source-tab") : null;
      if (!btn) return;
      shelfSource = btn.dataset.source || "all";
      try { localStorage.setItem(SHELF_SOURCE_KEY, shelfSource); } catch (e) {}
      updateSourceTabs();
      renderShelf();
    });
    let dragDepth = 0;
    window.addEventListener("dragover", function (ev) {
      if (ev.dataTransfer && Array.from(ev.dataTransfer.types || []).indexOf("Files") >= 0) {
        ev.preventDefault();
        document.body.classList.add("drag-files");
      }
    });
    window.addEventListener("dragleave", function (ev) {
      dragDepth = Math.max(0, dragDepth - 1);
      if (dragDepth === 0) document.body.classList.remove("drag-files");
    });
    window.addEventListener("drop", function (ev) {
      if (ev.dataTransfer && ev.dataTransfer.files && ev.dataTransfer.files.length) {
        ev.preventDefault();
        dragDepth = 0;
        document.body.classList.remove("drag-files");
        importFiles(ev.dataTransfer.files);
      }
    });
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
    ["mousemove", "mousedown", "keydown", "wheel", "touchstart", "focus", "pointerdown"].forEach(function (name) {
      window.addEventListener(name, markUserActivity, { passive: true });
    });
    document.addEventListener("scroll", markUserActivity, { capture: true, passive: true });
    document.addEventListener("visibilitychange", function () {
      if (document.visibilityState === "visible") {
        markUserActivity();
        lastActiveTick = Date.now();
      } else {
        flushHeartbeat(true);
      }
    });
    window.addEventListener("pagehide", function () { flushHeartbeat(true); });
    window.addEventListener("beforeunload", function () { flushHeartbeat(true); });
    setInterval(accumulateActive, 1000);
    setInterval(function () { if (activeBookId) flushHeartbeat(false); }, HEARTBEAT_INTERVAL_MS);
    updateHeader();
  }

  init();
})();
