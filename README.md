# ebook-reader MCP

把 AI 聊天窗口变成「电子书阅读器」的 MCP 服务：支持本地电子书（EPUB / TXT / Markdown / HTML 等）和微信读书（书架、目录、正文、进度同步）。零第三方依赖，只需 Python 3.9+ 标准库。

在聊天里说「打开《xxx》」「下一页」「跳到第三章」「搜一下灯塔」「打开我的微信读书书架」，AI 会调用本 MCP 的阅读工具，并把返回的正文原样贴在对话里作为阅读窗口。

## 功能

### 本地电子书

- 支持 `.txt`、`.epub`、`.md` / `.markdown`、`.html` / `.htm`
- `.pdf` 需要本机有 `pdftotext`（`brew install poppler`）
- `.mobi` / `.azw3` 需要本机有 Calibre 的 `ebook-convert`（`brew install --cask calibre`）
- TXT 自动识别 UTF-8 / UTF-16 / GB18030 / Big5，并按「第X章 / Chapter N / 序言」自动分章
- EPUB 解析 OPF + EPUB3 nav / EPUB2 NCX 目录，支持同一文件内 `#锚点` 分章（无 DRM 文件）
- **按正文标题自动分章**：当目录缺失或过少时，按 `h1`–`h3` 标题、标题样式（居中/加粗/`margin-top`/chapter 类）和章名模式（`第X章/回/节/卷/篇`、`Chapter N`、`學而第一`、`序/自序/後記` 等）切分章节，并过滤 Gutenberg 版权声明和句子型误判行
- 每页默认约 1500 字，支持 `page_size` 400–6000；自动保存阅读进度

### 微信读书

使用本机浏览器登录 `weread.qq.com` 的 Cookie，只读取**你自己账号**本来就能看的内容：

- 同步完整书架（自动合并书架索引与 `syncBook` 接口，支持归档/分组里的书）；`unified_shelf` 把本地书与微信读书合并成统一的最近阅读书架；`weread_books(group="文学")` / `unified_shelf(group="文学")` 可按微信读书分组筛选
- 查看完整章节目录、按章节标题搜索目录
- 正文全文搜索（`weread_search`），返回章节序号、标题与摘要片段，可用 `max_idx` 继续翻页
- 查看划线、书签和自己的想法（`weread_notes`），支持按文字筛选、按类型过滤；可导出为 Markdown/JSON/TXT 本地文件（`weread_export_notes`）
- 阅读统计（`weread_stats`）：书架已读/在读/未读数、格式分布、分组统计、累计读完本数；传 `book` 可看单本书的阅读人数、读完人数、今日在读、月均阅读、好友在读等
- 阅读 EPUB / TXT 章节正文，自动跨章翻页
- 保存本地阅读进度，并与微信读书**双向同步**（默认开启，可关闭；翻页异步推送，打开时远端的更新进度会自动拉取）
- **缓存与预取**：书架、目录/书籍信息、章节正文缓存到本地 SQLite；后台预取下一章（章首页同时预取上一章）；临时离线可继续读已缓存章节
- **稳定性与安全**：请求限速、网络/5xx/429 重试；接口返回 `Set-Cookie` 时自动更新本地 Cookie；登录超时（errCode -2012 等）先尝试从网站重新取 Cookie、再从本机 Edge/Chrome 重新提取并重试；macOS 首次读取 Chrome/Edge Safe Storage 会弹钥匙串授权，可选「始终允许」
- 不绕过付费/会员限制；需要购买的章节会返回提示；PDF 格式的微信读书电子书暂不支持提取文字

> 微信读书接入走的是网页版本地接口（非官方公开 API），页面结构或签名规则变化时可能需要同步调整；请仅在遵守服务条款的前提下读取自己账号可访问的内容。

## 安装与配置

### 1. 环境要求

- Python 3.9 或更高，无需安装第三方包
- 可选：`pdftotext`（PDF）、Calibre `ebook-convert`（MOBI/AZW3）
- 微信读书自动提取 Cookie 目前仅支持 macOS（Edge / Chrome）；其他系统可手动写 Cookie 文件

### 2. 在 opencode 中配置

编辑 `~/.config/opencode/opencode.json`（路径替换为本项目实际路径）：

```json
{
  "mcp": {
    "ebook-reader": {
      "type": "local",
      "command": ["python3", "/path/to/ebook-mcp/server.py"],
      "enabled": true,
      "environment": {
        "EBOOK_MCP_DIRS": "/path/to/ebook-mcp/samples"
      }
    }
  }
}
```

修改配置后需要退出并重启 opencode 才会生效。

### 3. 其他 MCP 客户端

本服务使用 stdio JSON-RPC（同时兼容 newline-delimited JSON 与 `Content-Length` 帧），启动命令：

```bash
python3 /path/to/ebook-mcp/server.py
```

## 书架目录

本地书架默认扫描：`~/Books`、`~/Documents/Books`、`~/Desktop/Books`、`~/Downloads`（仅电子书格式、浅层）、`~/ebooks`。

额外目录用环境变量追加（多个用 `:` 分隔）：

```bash
EBOOK_MCP_DIRS=/path/to/books:/another/path
```

也可以直接 `open_book(book="/绝对路径/书名.epub")` 打开任意位置的电子书。

## 提供的工具

| 工具 | 作用 |
| --- | --- |
| `list_books` | 看本地书架：编号、书名、作者、格式、上次读到第几页；可 `query` 关键词筛选 |
| `open_book` | 打开本地书：书籍信息、目录、当前页正文；可 `page` 指定页码或 `direction=next/prev`，`whole_chapter=true` 返回整章 |
| `read_page` | 本地书翻页（`direction=current/next/prev` 或 `page=N`），自动保存阅读进度；`whole_chapter=true` 返回整章（`next/prev` 切到下/上一章） |
| `get_toc` | 本地书完整目录（每项带起始页码） |
| `goto_chapter` | 本地书按目录编号或章节名关键词跳转，返回该章起始页正文；`whole_chapter=true` 返回整章 |
| `search_book` | 本地书内搜索，返回页码和上下文片段 |
| `unified_shelf` | 统一书架：合并本地书与微信读书，按最近阅读排序；`source` 可选 all/local/weread，`query` 筛选，`group` 筛微信读书分组 |
| `weread_books` | 列微信读书书架（书名、作者、格式、分组、阅读进度），支持 `query` 筛选、`group` 分组筛选 |
| `weread_search` | 微信读书正文全文搜索，返回章节序号、标题和摘要片段；返回 `max_idx` 可继续翻页 |
| `weread_notes` | 微信读书划线、书签和想法：`kind` 可选 all/highlights/bookmarks/thoughts，`query` 筛选 |
| `weread_stats` | 微信读书阅读统计：书架已读/在读/未读、格式分布、分组统计、累计读完；传 `book` 看单本书阅读人数等 |
| `weread_export_notes` | 导出划线/书签/想法到本地文件（md/json/txt，默认 `~/Documents/ebook-notes/`） |
| `weread_open_book` | 打开微信读书里的书：书籍信息、附近目录、当前页正文；`whole_chapter=true` 返回整章 |
| `weread_read_page` | 微信读书翻页（`direction=next/prev/current` 或 `page=N`），自动跨章、保存本地进度；`whole_chapter=true` 返回整章 |
| `weread_toc` | 微信读书章节目录，支持按标题关键词 `query` 搜索、`page` 翻页 |
| `weread_goto_chapter` | 按目录序号或章节标题关键词跳到微信读书章节起始页；`whole_chapter=true` 返回整章 |
| `weread_sync` | 进度双向同步：`status` / `pull` / `push` / `on` / `off` |
| `weread_refresh_cookie` | 从本机 Edge/Chrome 重新提取并验证微信读书 Cookie |

阅读进度保存在 `~/.config/ebook-mcp/state.json`（可用 `EBOOK_MCP_STATE_DIR` 改目录）。

### 渲染风格

阅读工具（本地和微信读书的 `open_book` / `read_page` / `goto_chapter`）支持 `render_style`：

- `classic`（默认）：带 `────` 分隔线和 `【章名】` 的经典输出
- `markdown`：`#` 书名、`>` 引用元信息、`##`/`###` 标题、`---` 分隔线、列表式目录，适合支持 Markdown 渲染的客户端
- `immersive`（沉浸模式）：隐藏书籍信息、目录、书眉和分隔线，只留章名 + 正文 + 页码
- `plain`：一行书眉 + 正文 + 页码的极简纯文本

传入 `render_style` 后会记住该选择，之后不传也沿用；传 `classic` 可切回默认。

## 微信读书 Cookie 与隐私

1. Cookie 文件：`~/.config/ebook-mcp/weread-cookie.txt`，内容为请求头里的 Cookie 值（`wr_vid=...; wr_skey=...` 等），权限 `600`。
2. 可用 `weread_refresh_cookie` 从本机 Edge/Chrome 的 Cookie 数据库自动提取（macOS 通过系统钥匙串解密，可能弹出授权提示）；也可以手动复制浏览器 Cookie 写入该文件。
3. Cookie 等同于登录态：**不要提交到仓库或发给别人**。工具不会把 Cookie 输出到对话或日志。
4. 书签、缓存和进度都在本机：`~/.config/ebook-mcp/`：
   - `state.json`：本地阅读进度、微信读书进度、设置
   - `cache/weread_cache.sqlite3`：微信读书书架/目录/章节缓存（默认保留最近 300 章，可用 `EBOOK_MCP_WEREAD_CACHE_CHAPTERS` 调整）
5. 只读取账号本身能打开的章节，不绕过付费/会员限制。

## 自动分章效果

用 Project Gutenberg 中文书验证：

- 《論語》：自动识别 20 章（學而第一 … 堯曰第二十）
- 《吶喊》：自动识别《吶喊》自序、一件小事、狂人日記、鴨的喜劇、端午節、故鄉、阿Q正傳等
- 本地样书：`samples/窗边读书会.txt`（可直接用于试用翻页、跳章、搜索）

## 本地聊天式阅读界面

`webapp/` 提供了一个本地通用阅读界面：外观类似 AI 聊天工具，但**不接任何 AI**。左侧同时显示本地图书和微信读书书架（支持 全部 / 微信读书 / 本地 筛选，带来源标记），**每本书有独立的聊天框/历史记录**；中间是消息流（每翻一页追加一条消息，可往上滚看历史），底部输入框只用文字命令控制阅读。本地图书可通过侧边栏「导入」按钮、拖拽文件到窗口，或命令 `导入 /path/to/book.epub` 导入（默认复制到 `~/Books`，可用 `EBOOK_IMPORT_DIR` 修改；支持 txt/epub/md/html）；本地书复用翻页/整章/章节/目录/搜索/渲染风格/本地进度，不参与微信读书进度和时长上报。微信读书部分复用本项目的 Cookie、缓存、预取和进度双向同步。

启动：

```bash
./webapp/run.sh
```

然后打开 `http://127.0.0.1:8765/`（默认只监听本机；可用 `EBOOK_READER_WEB_PORT` 改端口）。

常用命令：`书架`、`打开 书名`、`下一页`、`上一页`、`第3页`、`第3章`、`下一章`、`上一章`、`整章`、`目录`、`搜索 关键词`、`笔记`、`统计`、`同步` / `拉取进度` / `推送进度`、`换风格 markdown/immersive/plain/classic`、`状态`、`清空`、`帮助`。

界面默认浅色主题、参考 T3 Code 的简洁对话背景：顶栏标题不显示书名、可点击标题或右上角「定制」自定义（默认「微信读书阅读窗口」）；顶栏副标题只显示纯文字进度与渲染风格（不显示当前书名、不带背景色）；阅读消息输出也会自动隐藏当前书名（保留章节名和正文）。同一面板可定制双方名称和头像（1–2 个字符/表情，或 http(s) 图片地址）。底部提供「上一章 / 上一页 / 下一页 / 下一章」快捷按钮（「上一章」「下一章」返回整章内容），输入区背景与对话背景一致；Web 界面会统计实际活跃阅读时长（页面可见、120 秒内有操作，隐藏/闲置暂停），每 30 秒按微信读书网页端同样格式上报一次（`rt/ts/rn/sg`），切书或关闭页面时也会补报，从而计入微信读书阅读时长；书架加载时显示骨架屏；Cookie 失效、书架读取失败或进度/时长同步失败会在顶部显示可关闭提示条。

## 手动验证

```bash
cd ebook-mcp
python3 test_reader.py
python3 test_weread_algorithms.py
```

- `test_reader.py`：MCP 协议、本地 TXT/EPUB/MD/HTML 解析、分页、自动分章
- `test_weread_algorithms.py`：微信读书 URL 编码、请求签名、正文解码、Cookie 解密、SQLite 缓存回归测试

## 说明与限制

- 本地电子书只支持无 DRM 文件；EPUB 里的图片/复杂排版不会显示，只提取文字。
- 章节标题优先取自书内目录；没有目录的 TXT/MD 按标题行或文件名兜底。
- 微信读书为非官方网页接口接入，接口/页面变化时可能需要同步调整；只适合读取自己账号已登录、本来就能看的内容。
- 微信读书阅读进度同步只更新阅读位置；不会修改书架、笔记或购买记录。
- PDF/MOBI 依赖本机外部转换工具，未安装时会给出安装提示。
- 暂未支持导入微信读书导出的笔记/划线。
