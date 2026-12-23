"""Rendering style options for reading output (classic / markdown / plain)."""
STYLE_CLASSIC = "classic"
STYLE_MARKDOWN = "markdown"
STYLE_PLAIN = "plain"
STYLE_IMMERSIVE = "immersive"

ALIASES = {
    "classic": STYLE_CLASSIC,
    "default": STYLE_CLASSIC,
    "经典": STYLE_CLASSIC,
    "默认": STYLE_CLASSIC,
    "markdown": STYLE_MARKDOWN,
    "md": STYLE_MARKDOWN,
    "markdown风格": STYLE_MARKDOWN,
    "plain": STYLE_PLAIN,
    "text": STYLE_PLAIN,
    "纯文本": STYLE_PLAIN,
    "简洁": STYLE_PLAIN,
    "minimal": STYLE_PLAIN,
    "immersive": STYLE_IMMERSIVE,
    "沉浸": STYLE_IMMERSIVE,
    "沉浸模式": STYLE_IMMERSIVE,
    "阅读模式": STYLE_IMMERSIVE,
}


class StyleError(ValueError):
    pass


def normalize_style(value, default=STYLE_CLASSIC):
    if value is None:
        return default
    key = str(value).strip().lower()
    if not key:
        return default
    if key in ALIASES:
        return ALIASES[key]
    for name, style in (
        ("classic", STYLE_CLASSIC),
        ("markdown", STYLE_MARKDOWN),
        ("immersive", STYLE_IMMERSIVE),
        ("plain", STYLE_PLAIN),
    ):
        if name in key:
            return style
    raise StyleError("render_style 只能是 classic / markdown / plain / immersive")


def current_style(store):
    settings = store.data.setdefault("settings", {})
    try:
        return normalize_style(settings.get("render_style"), STYLE_CLASSIC)
    except StyleError:
        return STYLE_CLASSIC


def resolve_style(args, store):
    raw = None
    for key in ("render_style", "style"):
        if key in args and args.get(key) not in (None, ""):
            raw = args.get(key)
            break
    if raw is None:
        return current_style(store)
    try:
        style = normalize_style(raw)
    except StyleError as exc:
        raise ValueError(str(exc))
    settings = store.data.setdefault("settings", {})
    if settings.get("render_style") != style:
        settings["render_style"] = style
        store.save()
    return style


def strip_title_prefix(text, title):
    title = (title or "").strip()
    if not title:
        return text
    prefix = "【%s】\n" % title
    if text.startswith(prefix):
        return text[len(prefix):]
    return text