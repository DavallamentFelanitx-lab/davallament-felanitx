#!/usr/bin/env python3
"""
Zero-dependency compiler from Sveltia CMS folder collections (`content/`)
to a single optimized JSON bundle (`data/cms.json`) for the static site.

Supports:
  - Folder collections with `.md` (YAML frontmatter + Markdown body) and `.yaml`/`.yml`
  - Sveltia CMS i18n `multiple_files` with `omit_default_locale_from_filename: true`
    (`slug.md`, `slug.es.md`, `slug.en.md` / `slug.yaml`, `slug.es.yaml`, `slug.en.yaml`)
  - Safe Markdown-to-HTML rendering + plain paragraph extraction
  - Automatic localized date formatting & excerpt derivation when omitted
"""

from __future__ import annotations

import html
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
CONTENT_DIR = ROOT / "content"
DATA_DIR = ROOT / "data"
OUTPUT_FILE = DATA_DIR / "cms.json"

LOCALES = ("ca", "es", "en")
NON_DEFAULT_LOCALES = ("es", "en")

MONTHS = {
    "ca": [
        "de gener", "de febrer", "de març", "d'abril", "de maig", "de juny",
        "de juliol", "d'agost", "de setembre", "d'octubre", "de novembre", "de desembre",
    ],
    "es": [
        "de enero", "de febrero", "de marzo", "de abril", "de mayo", "de junio",
        "de julio", "de agosto", "de septiembre", "de octubre", "de noviembre", "de diciembre",
    ],
    "en": [
        "January", "February", "March", "April", "May", "June",
        "July", "August", "September", "October", "November", "December",
    ],
}


# ---------------------------------------------------------------------------
# Lightweight YAML Parser (compatible with Sveltia CMS / js-yaml output)
# ---------------------------------------------------------------------------

def strip_inline_comment(line: str) -> str:
    quote: str | None = None
    i = 0
    while i < len(line):
        ch = line[i]
        if quote:
            if ch == "\\" and quote == '"' and i + 1 < len(line):
                i += 2
                continue
            if ch == "'" and quote == "'" and i + 1 < len(line) and line[i + 1] == "'":
                i += 2
                continue
            if ch == quote:
                quote = None
        else:
            if ch in ('"', "'"):
                quote = ch
            elif ch == "#" and (i == 0 or line[i - 1].isspace()):
                return line[:i].rstrip()
        i += 1
    return line


def split_key_value(text: str) -> tuple[str, str] | None:
    quote: str | None = None
    i = 0
    while i < len(text):
        ch = text[i]
        if quote:
            if ch == "\\" and quote == '"' and i + 1 < len(text):
                i += 2
                continue
            if ch == "'" and quote == "'" and i + 1 < len(text) and text[i + 1] == "'":
                i += 2
                continue
            if ch == quote:
                quote = None
        else:
            if ch in ('"', "'"):
                quote = ch
            elif ch == ":" and (i + 1 == len(text) or text[i + 1].isspace()):
                return text[:i].strip(), text[i + 1:].strip()
        i += 1
    return None


def parse_scalar(raw: str) -> Any:
    val = raw.strip()
    if not val:
        return ""

    if val.startswith('"') and val.endswith('"') and len(val) >= 2:
        inner = val[1:-1]
        # Handle JSON-style escapes safely
        try:
            return json.loads(val)
        except Exception:
            return (
                inner.replace('\\"', '"')
                .replace("\\n", "\n")
                .replace("\\t", "\t")
                .replace("\\\\", "\\")
            )

    if val.startswith("'") and val.endswith("'") and len(val) >= 2:
        return val[1:-1].replace("''", "'")

    if val.startswith("[") and val.endswith("]"):
        inner = val[1:-1].strip()
        if not inner:
            return []
        items: list[Any] = []
        current = ""
        quote: str | None = None
        i = 0
        while i < len(inner):
            ch = inner[i]
            if quote:
                if ch == "\\" and quote == '"' and i + 1 < len(inner):
                    current += ch + inner[i + 1]
                    i += 2
                    continue
                if ch == quote:
                    quote = None
                current += ch
            else:
                if ch in ('"', "'"):
                    quote = ch
                    current += ch
                elif ch == ",":
                    items.append(parse_scalar(current))
                    current = ""
                else:
                    current += ch
            i += 1
        if current.strip():
            items.append(parse_scalar(current))
        return items

    if val == "true":
        return True
    if val == "false":
        return False
    if val in ("null", "~"):
        return None
    if re.match(r"^-?\d+$", val):
        return int(val)
    if re.match(r"^-?\d+\.\d+$", val):
        return float(val)

    return val


def is_block_marker(v: str) -> bool:
    return v in ("|", "|-", "|+", ">", ">-", ">+")


def parse_yaml_mapping(yaml_text: str) -> dict[str, Any]:
    lines = yaml_text.replace("\r\n", "\n").split("\n")
    obj: dict[str, Any] = {}
    active_list_key: str | None = None
    active_scalar_key: str | None = None
    active_prop_indent = 0
    block_key: str | None = None
    block_mode: str | None = None
    block_chomp: str = ""
    block_indent = -1
    block_lines: list[str] = []

    def flush_block() -> None:
        nonlocal block_key, block_mode, block_chomp, block_indent, block_lines
        if block_key is not None:
            if block_mode == ">":
                # Fold single newlines into spaces, keep blank lines as paragraph breaks
                paragraphs: list[str] = []
                buf: list[str] = []
                for ln in block_lines:
                    if ln.strip() == "":
                        if buf:
                            paragraphs.append(" ".join(buf))
                            buf = []
                    else:
                        buf.append(ln.strip())
                if buf:
                    paragraphs.append(" ".join(buf))
                text = "\n\n".join(paragraphs)
            else:
                text = "\n".join(block_lines)
            if block_chomp == "-":
                text = text.rstrip("\n")
            else:
                text = text.strip()
            obj[block_key] = text
        block_key = None
        block_mode = None
        block_chomp = ""
        block_indent = -1
        block_lines = []

    for raw_line in lines:
        if block_key is not None:
            stripped = raw_line.strip()
            indent = len(raw_line) - len(raw_line.lstrip(" "))
            if stripped == "":
                block_lines.append("")
                continue
            if block_indent == -1:
                if indent > active_prop_indent:
                    block_indent = indent
                else:
                    flush_block()
            if block_key is not None:
                if indent >= block_indent:
                    block_lines.append(raw_line[block_indent:])
                    continue
                flush_block()

        cleaned = strip_inline_comment(raw_line)
        trimmed = cleaned.strip()
        if not trimmed:
            continue

        indent = len(cleaned) - len(cleaned.lstrip(" "))

        if active_list_key is not None and indent > active_prop_indent and trimmed.startswith("- "):
            item_val = parse_scalar(trimmed[2:])
            if not isinstance(obj.get(active_list_key), list):
                obj[active_list_key] = []
            obj[active_list_key].append(item_val)
            active_scalar_key = None
            continue

        if (
            active_list_key is not None
            and indent > active_prop_indent + 1
            and isinstance(obj.get(active_list_key), list)
            and obj[active_list_key]
            and isinstance(obj[active_list_key][-1], str)
        ):
            obj[active_list_key][-1] = (obj[active_list_key][-1] + " " + trimmed).strip()
            continue

        kv = split_key_value(trimmed)
        if kv and indent == 0:
            k, v = kv
            k = str(parse_scalar(k))
            active_list_key = None
            active_scalar_key = None
            active_prop_indent = indent
            if is_block_marker(v):
                block_key = k
                block_mode = v[0]
                block_chomp = v[1:] if len(v) > 1 else ""
                block_indent = -1
                block_lines = []
            elif v == "":
                obj[k] = []
                active_list_key = k
            else:
                val = parse_scalar(v)
                obj[k] = val
                active_scalar_key = k if isinstance(val, str) else None
            continue

        if active_scalar_key is not None and indent > active_prop_indent:
            obj[active_scalar_key] = (str(obj[active_scalar_key]) + " " + trimmed).strip()

    flush_block()

    # Convert empty list placeholders that had no items and look like scalar fields? Keep lists as lists.
    return obj


def parse_content_file(path: Path) -> tuple[dict[str, Any], str]:
    raw = path.read_text(encoding="utf-8")
    if path.suffix.lower() == ".md":
        text = raw.replace("\r\n", "\n")
        if text.startswith("---\n"):
            end_match = re.search(r"\n---\s*(\n|$)", text[4:])
            if end_match:
                fm_text = text[4 : 4 + end_match.start()]
                body = text[4 + end_match.end() :].strip()
                return parse_yaml_mapping(fm_text), body
        return {}, text.strip()
    return parse_yaml_mapping(raw), ""


# ---------------------------------------------------------------------------
# Safe Markdown -> HTML & Plain Text Paragraphs
# ---------------------------------------------------------------------------

def normalize_asset_path(val: Any) -> str:
    s = str(val or "").strip()
    if not s:
        return ""
    if re.match(r"^https?://", s, re.I):
        return s
    return s.lstrip("/")


def render_inline_md(text: str) -> str:
    # Extract links and images first using placeholders so URLs aren't mangled
    tokens: list[str] = []

    def stash(html_frag: str) -> str:
        idx = len(tokens)
        tokens.append(html_frag)
        return f"\x00MDTOK{idx}\x00"

    # Inline code
    def repl_code(m: re.Match[str]) -> str:
        return stash(f"<code>{html.escape(m.group(1))}</code>")

    text = re.sub(r"`([^`\n]+)`", repl_code, text)

    # Images: ![alt](url)
    def repl_img(m: re.Match[str]) -> str:
        alt = html.escape(m.group(1).strip())
        src = html.escape(normalize_asset_path(m.group(2).strip()))
        return stash(f'<img src="{src}" alt="{alt}" loading="lazy">')

    text = re.sub(r"!\[([^\]]*)\]\(([^)\s]+)\)", repl_img, text)

    # Links: [label](url)
    def repl_link(m: re.Match[str]) -> str:
        label = html.escape(m.group(1).strip())
        url = m.group(2).strip()
        if not re.match(r"^(https?://|mailto:|tel:|/|#)", url, re.I):
            url = normalize_asset_path(url)
        safe_url = html.escape(url)
        ext = ' target="_blank" rel="noopener noreferrer"' if re.match(r"^https?://", url, re.I) else ""
        return stash(f'<a href="{safe_url}"{ext}>{label}</a>')

    text = re.sub(r"\[([^\]]+)\]\(([^)\s]+)\)", repl_link, text)

    # Escape remaining text
    text = html.escape(text)

    # Bold + italic, bold, italic, strikethrough
    text = re.sub(r"\*\*\*([^\*\n]+?)\*\*\*", r"<strong><em>\1</em></strong>", text)
    text = re.sub(r"\*\*([^\*\n]+?)\*\*", r"<strong>\1</strong>", text)
    text = re.sub(r"__([^_\n]+?)__", r"<strong>\1</strong>", text)
    text = re.sub(r"(?<!\w)\*([^\*\n]+?)\*(?!\w)", r"<em>\1</em>", text)
    text = re.sub(r"(?<!\w)_([^_\n]+?)_(?!\w)", r"<em>\1</em>", text)
    text = re.sub(r"~~([^~\n]+?)~~", r"<del>\1</del>", text)

    # Restore tokens
    for idx, frag in enumerate(tokens):
        text = text.replace(f"\x00MDTOK{idx}\x00", frag)
    return text


def markdown_to_html(md_text: str) -> str:
    if not md_text or not md_text.strip():
        return ""
    lines = md_text.replace("\r\n", "\n").split("\n")
    out: list[str] = []
    i = 0
    n = len(lines)

    while i < n:
        line = lines[i]
        stripped = line.strip()

        if not stripped:
            i += 1
            continue

        # Horizontal rule
        if re.match(r"^([-*_])\1{2,}$", stripped):
            out.append("<hr>")
            i += 1
            continue

        # Headings (# .. ####) -> map to h3 / h4 inside article bodies
        hm = re.match(r"^(#{1,6})\s+(.+)$", stripped)
        if hm:
            level = len(hm.group(1))
            tag = "h3" if level <= 3 else "h4"
            out.append(f"<{tag}>{render_inline_md(hm.group(2).strip())}</{tag}>")
            i += 1
            continue

        # Blockquote
        if stripped.startswith(">"):
            q_lines: list[str] = []
            while i < n and lines[i].strip().startswith(">"):
                q_lines.append(re.sub(r"^>\s?", "", lines[i].strip()))
                i += 1
            inner = markdown_to_html("\n".join(q_lines))
            out.append(f'<blockquote class="quote-box">{inner}</blockquote>')
            continue

        # Unordered list
        if re.match(r"^[-*+]\s+", stripped):
            items: list[str] = []
            while i < n and re.match(r"^[-*+]\s+", lines[i].strip()):
                items.append(render_inline_md(re.sub(r"^[-*+]\s+", "", lines[i].strip())))
                i += 1
            out.append("<ul>" + "".join(f"<li>{it}</li>" for it in items) + "</ul>")
            continue

        # Ordered list
        if re.match(r"^\d+\.\s+", stripped):
            items = []
            while i < n and re.match(r"^\d+\.\s+", lines[i].strip()):
                items.append(render_inline_md(re.sub(r"^\d+\.\s+", "", lines[i].strip())))
                i += 1
            out.append("<ol>" + "".join(f"<li>{it}</li>" for it in items) + "</ol>")
            continue

        # Paragraph (collect consecutive non-block lines)
        p_lines: list[str] = []
        while i < n:
            cur = lines[i].strip()
            if (
                not cur
                or re.match(r"^#{1,6}\s+", cur)
                or cur.startswith(">")
                or re.match(r"^[-*+]\s+", cur)
                or re.match(r"^\d+\.\s+", cur)
                or re.match(r"^([-*_])\1{2,}$", cur)
            ):
                break
            p_lines.append(cur)
            i += 1
        if p_lines:
            joined = "<br>".join(render_inline_md(pl) for pl in p_lines)
            out.append(f"<p>{joined}</p>")

    return "\n".join(out)


def strip_markdown_inline(text: str) -> str:
    s = re.sub(r"!\[([^\]]*)\]\([^)]+\)", r"\1", text)
    s = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", s)
    s = re.sub(r"[*_~`]+", "", s)
    s = re.sub(r"^#{1,6}\s+", "", s)
    s = re.sub(r"^>\s?", "", s)
    s = re.sub(r"^[-*+]\s+", "", s)
    return s.strip()


def markdown_to_paragraphs(md_text: str) -> list[str]:
    if not md_text or not md_text.strip():
        return []
    blocks = re.split(r"\n\s*\n", md_text.replace("\r\n", "\n").strip())
    paragraphs: list[str] = []
    for block in blocks:
        cleaned = " ".join(strip_markdown_inline(ln) for ln in block.splitlines() if ln.strip())
        if cleaned:
            paragraphs.append(cleaned)
    return paragraphs


def format_iso_date(iso_str: str, locale: str = "ca") -> str:
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})", str(iso_str or "").strip())
    if not m:
        return ""
    year, month, day = int(m.group(1)), int(m.group(2)), int(m.group(3))
    if not (1 <= month <= 12):
        return ""
    month_label = MONTHS.get(locale, MONTHS["ca"])[month - 1]
    if locale == "en":
        return f"{month_label} {day}, {year}"
    return f"{day} {month_label} de {year}"


def derive_excerpt(summary: str, paragraphs: list[str], max_len: int = 230) -> str:
    s = str(summary or "").strip()
    if s:
        return s
    if not paragraphs:
        return ""
    first = paragraphs[0]
    if len(first) <= max_len:
        return first
    cut = first[:max_len].rsplit(" ", 1)[0]
    return cut.rstrip(".,;:") + "…"


# ---------------------------------------------------------------------------
# Folder Collection Loader with i18n (`slug.md`, `slug.es.md`, `slug.en.md`)
# ---------------------------------------------------------------------------

def load_collection_entries(folder_name: str, extensions: tuple[str, ...] = (".md", ".yaml", ".yml")) -> list[dict[str, Any]]:
    folder = CONTENT_DIR / folder_name
    if not folder.exists():
        return []

    grouped: dict[str, dict[str, tuple[dict[str, Any], str]]] = {}

    for path in sorted(folder.iterdir()):
        if not path.is_file() or path.name.startswith("."):
            continue
        if path.suffix.lower() not in extensions:
            continue

        stem = path.stem  # e.g. "2026-04-03-edicio" or "2026-04-03-edicio.es"
        locale = "ca"
        slug = stem
        for loc in NON_DEFAULT_LOCALES:
            suffix = f".{loc}"
            if stem.endswith(suffix):
                locale = loc
                slug = stem[: -len(suffix)]
                break

        data, body = parse_content_file(path)
        grouped.setdefault(slug, {})[locale] = (data, body)

    entries: list[dict[str, Any]] = []
    for slug, locales_map in grouped.items():
        if "ca" not in locales_map:
            # Fallback to first available locale if default missing
            first_loc = next(iter(locales_map))
            base_data, base_body = locales_map[first_loc]
        else:
            base_data, base_body = locales_map["ca"]

        entry: dict[str, Any] = {
            "_slug": slug,
            "_data": base_data,
            "_body": base_body,
            "_locales": {
                loc: locales_map[loc]
                for loc in NON_DEFAULT_LOCALES
                if loc in locales_map
            },
        }
        entries.append(entry)

    return entries


def as_int(val: Any, default: int = 9999) -> int:
    try:
        return int(val)
    except Exception:
        return default


def as_str(val: Any) -> str:
    if val is None or isinstance(val, list):
        return ""
    return str(val).strip()


def as_str_list(val: Any) -> list[str]:
    if isinstance(val, list):
        return [str(x).strip() for x in val if str(x).strip()]
    if isinstance(val, str) and val.strip():
        return [x.strip() for x in val.split(",") if x.strip()]
    return []


# ---------------------------------------------------------------------------
# Per-Collection Compilers
# ---------------------------------------------------------------------------

def build_hero() -> list[dict[str, Any]]:
    out = []
    for entry in load_collection_entries("hero"):
        d = entry["_data"]
        item = {
            "id": as_str(d.get("id")) or entry["_slug"],
            "ordre": as_int(d.get("ordre"), 999),
            "imatge": normalize_asset_path(d.get("imatge")),
            "etiqueta": as_str(d.get("etiqueta")),
            "titol": as_str(d.get("titol")),
            "subtitol": as_str(d.get("subtitol")),
        }
        i18n = {}
        for loc, (ld, _) in entry["_locales"].items():
            loc_obj = {
                "etiqueta": as_str(ld.get("etiqueta")),
                "titol": as_str(ld.get("titol")),
                "subtitol": as_str(ld.get("subtitol")),
            }
            if any(loc_obj.values()):
                i18n[loc] = loc_obj
        if i18n:
            item["i18n"] = i18n
        out.append(item)
    out.sort(key=lambda x: (x["ordre"], x["id"]))
    return out


def build_cronologia() -> list[dict[str, Any]]:
    out = []
    for entry in load_collection_entries("cronologia"):
        d = entry["_data"]
        body = entry["_body"] or as_str(d.get("text"))
        paragraphs = markdown_to_paragraphs(body)
        item = {
            "id": as_str(d.get("id")) or entry["_slug"],
            "ordre": as_int(d.get("ordre"), 999),
            "any": as_str(d.get("any")),
            "titol": as_str(d.get("titol")),
            "text": " ".join(paragraphs) if paragraphs else as_str(d.get("text")),
            "bodyHtml": markdown_to_html(body),
        }
        i18n = {}
        for loc, (ld, lb) in entry["_locales"].items():
            lbody = lb or as_str(ld.get("text"))
            lparas = markdown_to_paragraphs(lbody)
            loc_obj = {
                "any": as_str(ld.get("any")) or item["any"],
                "titol": as_str(ld.get("titol")),
                "text": " ".join(lparas) if lparas else as_str(ld.get("text")),
                "bodyHtml": markdown_to_html(lbody),
            }
            if loc_obj["titol"] or loc_obj["text"]:
                i18n[loc] = loc_obj
        if i18n:
            item["i18n"] = i18n
        out.append(item)
    out.sort(key=lambda x: (x["ordre"], x["id"]))
    return out


def build_representacio() -> list[dict[str, Any]]:
    out = []
    for entry in load_collection_entries("representacio"):
        d = entry["_data"]
        body = entry["_body"]
        paragraphs = markdown_to_paragraphs(body)
        if not paragraphs and isinstance(d.get("paragrefs"), list):
            paragraphs = [str(p).strip() for p in d["paragrefs"] if str(p).strip()]
            body = "\n\n".join(paragraphs)
        item = {
            "id": as_str(d.get("id")) or entry["_slug"],
            "ordre": as_int(d.get("ordre"), 999),
            "etiqueta": as_str(d.get("etiqueta")),
            "titol": as_str(d.get("titol")),
            "imatge": normalize_asset_path(d.get("imatge")),
            "paragrefs": paragraphs,
            "bodyHtml": markdown_to_html(body),
            "cita": as_str(d.get("cita")),
            "autorCita": as_str(d.get("autorCita")),
            "spotifyUrl": as_str(d.get("spotifyUrl")),
            "youtubeUrl": as_str(d.get("youtubeUrl")),
            "audioUrl": as_str(d.get("audioUrl")),
        }
        i18n = {}
        for loc, (ld, lb) in entry["_locales"].items():
            lbody = lb
            lparas = markdown_to_paragraphs(lbody)
            loc_obj = {
                "etiqueta": as_str(ld.get("etiqueta")),
                "titol": as_str(ld.get("titol")),
                "paragrefs": lparas,
                "bodyHtml": markdown_to_html(lbody),
                "cita": as_str(ld.get("cita")),
                "autorCita": as_str(ld.get("autorCita")),
            }
            if loc_obj["titol"] or loc_obj["paragrefs"]:
                i18n[loc] = loc_obj
        if i18n:
            item["i18n"] = i18n
        out.append(item)
    out.sort(key=lambda x: (x["ordre"], x["id"]))
    return out


def build_escenes() -> list[dict[str, Any]]:
    out = []
    for entry in load_collection_entries("escenes"):
        d = entry["_data"]
        body = entry["_body"] or as_str(d.get("descripcio"))
        paragraphs = markdown_to_paragraphs(body)
        item = {
            "id": as_str(d.get("id")) or entry["_slug"],
            "ordre": as_int(d.get("ordre"), 999),
            "numero": as_str(d.get("numero")),
            "titol": as_str(d.get("titol")),
            "lloc": as_str(d.get("lloc")),
            "imatge": normalize_asset_path(d.get("imatge")),
            "imatge2": normalize_asset_path(d.get("imatge2")),
            "imatge3": normalize_asset_path(d.get("imatge3")),
            "descripcio": " ".join(paragraphs) if paragraphs else "",
            "bodyHtml": markdown_to_html(body),
            "atmosfera": as_str(d.get("atmosfera")),
            "audioUrl": as_str(d.get("audioUrl")),
            "albumGaleria": as_str(d.get("albumGaleria")),
            "personatges": as_str_list(d.get("personatges")),
        }
        i18n = {}
        for loc, (ld, lb) in entry["_locales"].items():
            lbody = lb or as_str(ld.get("descripcio"))
            lparas = markdown_to_paragraphs(lbody)
            loc_obj = {
                "titol": as_str(ld.get("titol")),
                "lloc": as_str(ld.get("lloc")),
                "descripcio": " ".join(lparas) if lparas else "",
                "bodyHtml": markdown_to_html(lbody),
                "atmosfera": as_str(ld.get("atmosfera")),
                "personatges": as_str_list(ld.get("personatges")),
            }
            if loc_obj["titol"] or loc_obj["descripcio"] or loc_obj["personatges"]:
                i18n[loc] = loc_obj
        if i18n:
            item["i18n"] = i18n
        out.append(item)
    out.sort(key=lambda x: (x["ordre"], x["id"]))
    return out


def build_junta() -> list[dict[str, Any]]:
    out = []
    for entry in load_collection_entries("junta"):
        d = entry["_data"]
        item = {
            "id": as_str(d.get("id")) or entry["_slug"],
            "ordre": as_int(d.get("ordre"), 999),
            "carrec": as_str(d.get("carrec")),
            "nom": as_str(d.get("nom")),
            "area": as_str(d.get("area")),
        }
        i18n = {}
        for loc, (ld, _) in entry["_locales"].items():
            loc_obj = {
                "carrec": as_str(ld.get("carrec")),
                "area": as_str(ld.get("area")),
            }
            if loc_obj["carrec"] or loc_obj["area"]:
                i18n[loc] = loc_obj
        if i18n:
            item["i18n"] = i18n
        out.append(item)
    out.sort(key=lambda x: (x["ordre"], x["id"]))
    return out


def build_noticies() -> list[dict[str, Any]]:
    out = []
    for entry in load_collection_entries("noticies"):
        d = entry["_data"]
        body = entry["_body"]
        paragraphs = markdown_to_paragraphs(body)
        if not paragraphs and isinstance(d.get("cos"), list):
            paragraphs = [str(p).strip() for p in d["cos"] if str(p).strip()]
            body = "\n\n".join(paragraphs)
        iso = as_str(d.get("dataIso"))
        visible_date = as_str(d.get("data")) or format_iso_date(iso, "ca")
        excerpt = derive_excerpt(as_str(d.get("resum")), paragraphs)
        item = {
            "id": as_str(d.get("id")) or entry["_slug"],
            "titol": as_str(d.get("titol")),
            "categoria": as_str(d.get("categoria")),
            "data": visible_date,
            "dataIso": iso,
            "destacada": bool(d.get("destacada", False)),
            "imatge": normalize_asset_path(d.get("imatge")),
            "cartell": normalize_asset_path(d.get("cartell")),
            "imatge3": normalize_asset_path(d.get("imatge3")),
            "font": as_str(d.get("font")),
            "fontUrl": as_str(d.get("fontUrl")),
            "resum": excerpt,
            "etiquetes": as_str_list(d.get("etiquetes")),
            "cos": paragraphs,
            "bodyHtml": markdown_to_html(body),
            "lectura": as_str(d.get("lectura")),
        }
        i18n = {}
        for loc, (ld, lb) in entry["_locales"].items():
            lbody = lb
            lparas = markdown_to_paragraphs(lbody)
            loc_obj = {
                "titol": as_str(ld.get("titol")),
                "categoria": as_str(ld.get("categoria")),
                "data": as_str(ld.get("data")) or format_iso_date(iso, loc),
                "resum": derive_excerpt(as_str(ld.get("resum")), lparas),
                "etiquetes": as_str_list(ld.get("etiquetes")),
                "cos": lparas,
                "bodyHtml": markdown_to_html(lbody),
            }
            if loc_obj["titol"] or loc_obj["cos"] or loc_obj["resum"]:
                i18n[loc] = loc_obj
        if i18n:
            item["i18n"] = i18n
        out.append(item)
    out.sort(key=lambda x: (x["dataIso"] or "0000-00-00", x["id"]), reverse=True)
    return out


def build_galeria() -> list[dict[str, Any]]:
    out = []
    for entry in load_collection_entries("galeria"):
        d = entry["_data"]
        item = {
            "id": as_str(d.get("id")) or entry["_slug"],
            "ordre": as_int(d.get("ordre"), 999),
            "imatge": normalize_asset_path(d.get("imatge")),
            "album": as_str(d.get("album")),
            "any": as_str(d.get("any")),
            "titol": as_str(d.get("titol")),
            "descripcio": as_str(d.get("descripcio")),
            "credit": as_str(d.get("credit")),
            "lloc": as_str(d.get("lloc")),
        }
        i18n = {}
        for loc, (ld, _) in entry["_locales"].items():
            loc_obj = {
                "titol": as_str(ld.get("titol")),
                "descripcio": as_str(ld.get("descripcio")),
                "lloc": as_str(ld.get("lloc")),
            }
            if any(loc_obj.values()):
                i18n[loc] = loc_obj
        if i18n:
            item["i18n"] = i18n
        out.append(item)
    out.sort(key=lambda x: (-as_int(x["any"], 0), x["ordre"], x["id"]))
    return out


def build_multimedia() -> list[dict[str, Any]]:
    out = []
    for entry in load_collection_entries("multimedia"):
        d = entry["_data"]
        item = {
            "id": as_str(d.get("id")) or entry["_slug"],
            "ordre": as_int(d.get("ordre"), 999),
            "titol": as_str(d.get("titol")),
            "youtubeUrl": as_str(d.get("youtubeUrl")),
            "etiqueta": as_str(d.get("etiqueta")),
            "any": as_str(d.get("any")),
            "font": as_str(d.get("font")),
            "descripcio": as_str(d.get("descripcio")),
        }
        i18n = {}
        for loc, (ld, _) in entry["_locales"].items():
            loc_obj = {
                "titol": as_str(ld.get("titol")),
                "etiqueta": as_str(ld.get("etiqueta")),
                "descripcio": as_str(ld.get("descripcio")),
            }
            if any(loc_obj.values()):
                i18n[loc] = loc_obj
        if i18n:
            item["i18n"] = i18n
        out.append(item)
    out.sort(key=lambda x: (-as_int(x["any"], 0), x["ordre"], x["id"]))
    return out


def build_pagines() -> dict[str, Any]:
    out: dict[str, Any] = {}
    for entry in load_collection_entries("pagines"):
        d = entry["_data"]
        slug = entry["_slug"]
        body = entry["_body"]
        paragraphs = markdown_to_paragraphs(body)
        item = {
            "id": slug,
            "titol": as_str(d.get("titol")),
            "imatge": normalize_asset_path(d.get("imatge")),
            "paragrefs": paragraphs,
            "bodyHtml": markdown_to_html(body),
            "cita": as_str(d.get("cita")),
            "autorCita": as_str(d.get("autorCita")),
            "titolCronologia": as_str(d.get("titolCronologia")),
        }
        i18n = {}
        for loc, (ld, lb) in entry["_locales"].items():
            lparas = markdown_to_paragraphs(lb)
            loc_obj = {
                "titol": as_str(ld.get("titol")),
                "paragrefs": lparas,
                "bodyHtml": markdown_to_html(lb),
                "cita": as_str(ld.get("cita")),
                "autorCita": as_str(ld.get("autorCita")),
                "titolCronologia": as_str(ld.get("titolCronologia")),
            }
            if any(v for v in loc_obj.values()):
                i18n[loc] = loc_obj
        if i18n:
            item["i18n"] = i18n
        out[slug] = item
    return out


def build_estil() -> dict[str, Any]:
    estil_path = DATA_DIR / "estil.yaml"
    if not estil_path.exists():
        return {}
    return parse_yaml_mapping(estil_path.read_text(encoding="utf-8"))


def build_seccions() -> dict[str, bool]:
    defaults = {
        "historia": True,
        "representacio": True,
        "escenes": True,
        "entitat": True,
        "noticies": True,
        "galeria": True,
        "multimedia": True,
    }
    seccions_path = DATA_DIR / "seccions.yaml"
    if not seccions_path.exists():
        return defaults
    parsed = parse_yaml_mapping(seccions_path.read_text(encoding="utf-8"))
    for k in defaults:
        if k in parsed:
            defaults[k] = bool(parsed[k])
    return defaults


def main() -> None:
    bundle = {
        "hero": build_hero(),
        "cronologia": build_cronologia(),
        "representacio": build_representacio(),
        "escenes": build_escenes(),
        "junta": build_junta(),
        "noticies": build_noticies(),
        "galeria": build_galeria(),
        "multimedia": build_multimedia(),
        "pagines": build_pagines(),
        "estil": build_estil(),
        "seccions": build_seccions(),
    }

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    new_json = json.dumps(bundle, ensure_ascii=False, indent=2) + "\n"
    if OUTPUT_FILE.exists() and OUTPUT_FILE.read_text(encoding="utf-8") == new_json:
        print("data/cms.json already up to date.")
        return

    OUTPUT_FILE.write_text(new_json, encoding="utf-8")
    counts = ", ".join(
        f"{k}={len(v)}" for k, v in bundle.items() if isinstance(v, list)
    )
    print(f"Built data/cms.json ({counts})")


if __name__ == "__main__":
    main()
