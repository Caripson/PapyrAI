#!/usr/bin/env python3
from __future__ import annotations

import argparse
import concurrent.futures
import copy
import csv
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Optional

try:
    import yaml
except ImportError:  # pragma: no cover
    yaml = None

try:
    from bs4 import BeautifulSoup
except ImportError:  # pragma: no cover
    BeautifulSoup = None

PRUNE_NAMES = {
    ".git",
    ".venv",
    ".pytest_cache",
    ".ruff_cache",
    ".e2e-cache",
    ".papyrai-cache",
    "node_modules",
    "__pycache__",
}
CONFIG_CANDIDATES = [
    "papyrai.yml",
    "papyrai.yaml",
    ".papyrai.yml",
    ".papyrai.yaml",
]
DEFAULT_MARKDOWN_EXTENSIONS = (
    "markdown+footnotes+pipe_tables+table_captions+backtick_code_blocks+autolink_bare_uris"
)
EMOJI_RE = re.compile(
    "[\U0001F300-\U0001FAFF\U0001F600-\U0001F64F\U0001F1E6-\U0001F1FF\u2600-\u27BF\uFE0F\u200D]"
)
MARKDOWN_IMAGE_RE = re.compile(r"!\[[^\]]*\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
HTML_IMAGE_RE = re.compile(r"<img\b[^>]*\bsrc=[\"']([^\"']+)[\"']", re.IGNORECASE)
HEADING_RE = re.compile(r"^(#{1,6})\s+(.*?)\s*$", re.MULTILINE)
REMOTE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://")
BADGE_HOST_RE = re.compile(
    r"shields\.io|badgen\.net|/badge|badge|circleci\.com|codecov\.io|coveralls\.io|"
    r"sonarcloud\.io|readthedocs|github\.com/.*/badge|/actions/workflows/.*badge",
    re.IGNORECASE,
)
HAS_LXML = importlib.util.find_spec("lxml") is not None
REPORT_FIELDS = [
    "status",
    "url",
    "outfile",
    "title",
    "reason",
    "elapsed_seconds",
    "sections",
    "error",
]
BUILTIN_PROFILES: dict[str, dict[str, Any]] = {
    "print": {
        "build": {
            "pdf_engine": "tectonic",
            "highlight_style": "breezeDark",
        },
        "document": {
            "toc": True,
            "number_sections": True,
            "title_page": True,
        },
    },
    "screen": {
        "build": {
            "pdf_engine": "wkhtmltopdf",
            "highlight_style": "breezeDark",
        },
        "document": {
            "toc": True,
            "number_sections": False,
            "title_page": True,
        },
    },
    "notebooklm": {
        "build": {
            "pdf_engine": "wkhtmltopdf",
            "no_images": True,
            "keep_badges": False,
            "keep_emoji": False,
        },
        "document": {
            "toc": False,
            "number_sections": False,
            "title_page": True,
        },
    },
}


@dataclass
class SectionPlan:
    kind: str
    label: str
    source_path: Optional[Path] = None
    relpath: Optional[str] = None
    content: Optional[str] = None
    url: Optional[str] = None


class CliError(RuntimeError):
    pass


def eprint(*args: Any) -> None:
    print(*args, file=sys.stderr)


def fail(message: str, code: int = 1) -> "None":
    raise SystemExit(code if message is None else _print_and_return_code(message, code))


def _print_and_return_code(message: str, code: int) -> int:
    eprint(f"Error: {message}")
    return code


def run_command(
    cmd: list[str],
    *,
    cwd: Optional[Path] = None,
    input_text: Optional[str] = None,
    capture: bool = True,
) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        cmd,
        cwd=str(cwd) if cwd else None,
        input=input_text,
        text=True,
        capture_output=capture,
        check=False,
    )
    if proc.returncode != 0:
        stderr = (proc.stderr or "").strip()
        stdout = (proc.stdout or "").strip()
        detail = stderr or stdout or f"command failed: {' '.join(cmd)}"
        raise CliError(detail)
    return proc


def normpath(value: str, base: Optional[Path] = None) -> Path:
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = (base or Path.cwd()) / path
    return path.resolve(strict=False)


def git_root(start: Path) -> Optional[Path]:
    try:
        proc = run_command(["git", "rev-parse", "--show-toplevel"], cwd=start)
    except CliError:
        return None
    output = (proc.stdout or "").strip()
    return Path(output) if output else None


def which(name: str) -> Optional[str]:
    return shutil.which(name)


def detect_pdf_engine(preferred: Optional[str] = None) -> Optional[str]:
    if preferred:
        if which(preferred):
            return preferred
        raise CliError(f"Requested PDF engine not found in PATH: {preferred}")
    for candidate in ("tectonic", "wkhtmltopdf", "xelatex", "pdflatex"):
        if which(candidate):
            return candidate
    return None


def sha256_text(value: str) -> str:
    import hashlib

    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def sha256_bytes(value: bytes) -> str:
    import hashlib

    return hashlib.sha256(value).hexdigest()


def slugify(text: str, fallback: str = "item") -> str:
    text = "_".join((text or "").strip().split())
    if not text:
        text = fallback
    out: list[str] = []
    for ch in text:
        if ch.isalnum() or ch in "-._":
            out.append(ch)
        else:
            out.append("_")
    cleaned = "".join(out).strip("._")
    while "__" in cleaned:
        cleaned = cleaned.replace("__", "_")
    return cleaned or fallback


def dedupe(items: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    ordered: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            ordered.append(item)
    return ordered


def coerce_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"1", "true", "yes", "on"}:
            return True
        if normalized in {"0", "false", "no", "off"}:
            return False
    return default


def as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


def deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = deep_merge(merged[key], value)
        else:
            merged[key] = copy.deepcopy(value)
    return merged


def split_patterns(values: Iterable[str]) -> list[str]:
    patterns: list[str] = []
    for raw in values:
        for part in str(raw).split(","):
            pattern = part.strip()
            if pattern:
                patterns.append(pattern)
    return patterns


def pattern_matches(relpath: str, basename: str, patterns: list[str]) -> bool:
    rel_l = relpath.lower()
    base_l = basename.lower()
    for pattern in patterns:
        pat = pattern.lower()
        if (
            Path(rel_l).match(pat)
            or rel_l == pat
            or base_l == pat
            or fnmatch(rel_l, pat)
            or fnmatch(base_l, pat)
        ):
            return True
    return False


def fnmatch(text: str, pattern: str) -> bool:
    import fnmatch as fnm

    return fnm.fnmatchcase(text, pattern)


def load_yaml(path: Path) -> dict[str, Any]:
    if yaml is None:
        raise CliError("PyYAML is required for config support")
    if not path.exists():
        raise CliError(f"Config file not found: {path}")
    with path.open("r", encoding="utf-8") as handle:
        data = yaml.safe_load(handle) or {}
    if not isinstance(data, dict):
        raise CliError(f"YAML root must be a mapping in {path}")
    return data


def discover_config(explicit: Optional[str], disabled: bool, base_url: Path) -> Optional[Path]:
    if disabled:
        return None
    if explicit:
        return normpath(explicit)
    for root in dedupe([str(Path.cwd()), str(base_url)]):
        base = Path(root)
        for name in CONFIG_CANDIDATES:
            candidate = base / name
            if candidate.is_file():
                return candidate.resolve(strict=False)
    return None


def resolve_config(args: argparse.Namespace, mode: str) -> tuple[dict[str, Any], Optional[Path]]:
    tentative_base = normpath(args.base_url) if getattr(args, "base_url", None) else git_root(Path.cwd()) or Path.cwd()
    config_path = discover_config(getattr(args, "config", None), getattr(args, "no_config", False), tentative_base)
    raw_config: dict[str, Any] = {}
    if config_path:
        raw_config = load_yaml(config_path)

    manifest_path = getattr(args, "manifest", None)
    if manifest_path:
        manifest_resolved = normpath(manifest_path, config_path.parent if config_path else Path.cwd())
        raw_config = deep_merge(raw_config, load_yaml(manifest_resolved))

    profiles = raw_config.get("profiles", {}) if isinstance(raw_config.get("profiles"), dict) else {}
    config_profiles = dedupe([p for p in as_list(raw_config.get("build", {}).get("profile")) if p])
    cli_profiles = dedupe([p for p in as_list(getattr(args, "profile", None)) if p])
    selected_profiles = dedupe(config_profiles + cli_profiles)

    effective: dict[str, Any] = {}
    for profile_name in config_profiles:
        layer: dict[str, Any] = {}
        if profile_name in BUILTIN_PROFILES:
            layer = deep_merge(layer, BUILTIN_PROFILES[profile_name])
        if profile_name in profiles:
            layer = deep_merge(layer, profiles[profile_name])
        elif profile_name not in BUILTIN_PROFILES:
            raise CliError(f"Unknown profile: {profile_name}")
        effective = deep_merge(effective, layer)
    effective = deep_merge(effective, copy.deepcopy({k: v for k, v in raw_config.items() if k != "profiles"}))
    for profile_name in cli_profiles:
        layer = {}
        if profile_name in BUILTIN_PROFILES:
            layer = deep_merge(layer, BUILTIN_PROFILES[profile_name])
        if profile_name in profiles:
            layer = deep_merge(layer, profiles[profile_name])
        elif profile_name not in BUILTIN_PROFILES:
            raise CliError(f"Unknown profile: {profile_name}")
        effective = deep_merge(effective, layer)

    if mode == "build":
        effective = apply_build_cli_overrides(effective, args, config_path)
    else:
        effective = apply_batch_cli_overrides(effective, args, config_path)

    effective.setdefault("document", {})
    effective.setdefault("build", {})
    effective.setdefault("sections", [])
    effective["runtime"] = {
        "config_path": str(config_path) if config_path else None,
        "profiles": selected_profiles,
    }
    return effective, config_path


def apply_env_defaults(effective: dict[str, Any]) -> dict[str, Any]:
    build = effective.setdefault("build", {})
    if os.environ.get("HL_STYLE"):
        build["highlight_style"] = os.environ["HL_STYLE"]
    if os.environ.get("KEEP_BADGES") is not None:
        build["keep_badges"] = coerce_bool(os.environ.get("KEEP_BADGES"))
    if os.environ.get("KEEP_EMOJI") is not None:
        build["keep_emoji"] = coerce_bool(os.environ.get("KEEP_EMOJI"))
    if os.environ.get("NO_IMAGES") is not None:
        build["no_images"] = coerce_bool(os.environ.get("NO_IMAGES"))
    return effective


def apply_build_cli_overrides(
    effective: dict[str, Any], args: argparse.Namespace, config_path: Optional[Path]
) -> dict[str, Any]:
    effective = apply_env_defaults(copy.deepcopy(effective))
    build = effective.setdefault("build", {})
    document = effective.setdefault("document", {})

    if args.base_url:
        build["base_url"] = str(normpath(args.base_url))
    if args.do_all:
        build["all"] = True
    if args.outfile:
        build["output"] = args.outfile
    if args.pdf_engine:
        build["pdf_engine"] = args.pdf_engine
    if args.highlight_style:
        build["highlight_style"] = args.highlight_style
    if args.cache_dir:
        build["cache_dir"] = args.cache_dir
    if args.no_cache:
        build["no_cache"] = True
    if args.keep_badges:
        build["keep_badges"] = True
    if args.keep_emoji:
        build["keep_emoji"] = True
    if args.no_images:
        build["no_images"] = True
    if args.allow_remote_images:
        build["allow_remote_images"] = True
    if args.keep_temp:
        build["keep_temp"] = True
    if args.debug:
        build["debug"] = True
    if args.strict:
        build["strict"] = True
    if args.dry_run:
        build["dry_run"] = True
    if args.preflight_only:
        build["preflight_only"] = True
    if args.dump_metadata:
        build["dump_metadata"] = True
    if args.exclude:
        build["exclude"] = as_list(build.get("exclude")) + list(args.exclude)
    if args.include:
        build["include"] = as_list(build.get("include")) + list(args.include)

    if args.title is not None:
        document["title"] = args.title
    if args.subtitle is not None:
        document["subtitle"] = args.subtitle
    if args.author is not None:
        document["author"] = args.author
    if args.date is not None:
        document["date"] = args.date
    if args.lang is not None:
        document["lang"] = args.lang
    if args.logo is not None:
        document["logo"] = args.logo
    if args.no_title_page:
        document["title_page"] = False
    if args.toc:
        document["toc"] = True
    if args.no_toc:
        document["toc"] = False
    if args.number_sections:
        document["number_sections"] = True

    cli_sections: list[dict[str, Any]] = []
    if args.intro:
        cli_sections.append({"type": "intro", "text": args.intro})
    if args.url_meta:
        cli_sections.append({"type": "url-meta", "url": args.url_meta})
    if args.url:
        cli_sections.append({"type": "url", "url": args.url})
    base_sections = as_list(effective.get("sections"))
    if args.do_all and not base_sections:
        base_sections = [{"type": "auto"}]
    if args.credits:
        base_sections = base_sections + [{"type": "credits", "text": args.credits}]
    effective["sections"] = cli_sections + base_sections

    if config_path:
        document["_config_dir"] = str(config_path.parent)
    return effective


def apply_batch_cli_overrides(
    effective: dict[str, Any], args: argparse.Namespace, config_path: Optional[Path]
) -> dict[str, Any]:
    effective = apply_env_defaults(copy.deepcopy(effective))
    batch = effective.setdefault("batch", {})
    build = effective.setdefault("build", {})
    if args.base_url:
        build["base_url"] = str(normpath(args.base_url))
    batch["sitemap"] = args.sitemap
    batch["outdir"] = args.outdir
    if args.limit is not None:
        batch["limit"] = args.limit
    if args.jobs is not None:
        batch["jobs"] = args.jobs
    if args.resume:
        batch["resume"] = True
    if args.report:
        batch["report"] = args.report
    if args.retries is not None:
        batch["retries"] = args.retries
    if args.fail_fast:
        batch["fail_fast"] = True
    if args.pdf_engine:
        build["pdf_engine"] = args.pdf_engine
    if args.keep_temp:
        build["keep_temp"] = True
    if args.debug:
        build["debug"] = True
    if config_path:
        effective.setdefault("document", {})["_config_dir"] = str(config_path.parent)
    return effective


def default_build_settings() -> dict[str, Any]:
    return {
        "all": False,
        "highlight_style": "breezeDark",
        "keep_badges": False,
        "keep_emoji": False,
        "no_images": False,
        "allow_remote_images": False,
        "cache_dir": ".papyrai-cache",
        "no_cache": False,
        "strict": False,
        "keep_temp": False,
        "debug": False,
        "dry_run": False,
        "preflight_only": False,
        "dump_metadata": False,
        "exclude": [],
        "include": [],
        "prune_dirs": sorted(PRUNE_NAMES),
    }


def default_document_settings() -> dict[str, Any]:
    return {
        "toc": True,
        "number_sections": False,
        "title_page": True,
        "variables": {},
        "keywords": [],
    }


def resolve_effective_build(config: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any], Path, Path]:
    build = deep_merge(default_build_settings(), config.get("build", {}))
    document = deep_merge(default_document_settings(), config.get("document", {}))
    base_url = normpath(build.get("base_url") or str(git_root(Path.cwd()) or Path.cwd()))
    config_dir = Path(document.get("_config_dir") or base_url)

    cache_dir_value = build.get("cache_dir") or ".papyrai-cache"
    cache_dir = normpath(str(cache_dir_value), base_url)
    build["cache_dir"] = str(cache_dir)
    build["base_url"] = str(base_url)

    if document.get("logo"):
        document["logo"] = str(normpath(str(document["logo"]), config_dir))
    if build.get("template"):
        build["template"] = str(normpath(str(build["template"]), config_dir))
    if build.get("css"):
        css_items = [str(normpath(str(item), config_dir)) for item in as_list(build.get("css"))]
        build["css"] = css_items

    output_value = build.get("output")
    output_path = normpath(str(output_value), base_url) if output_value else base_url / "output.pdf"
    build["output"] = str(output_path)
    return build, document, base_url, cache_dir


def iter_markdown_files(base_url: Path, prune_names: set[str]) -> Iterable[Path]:
    for root, dirs, files in os.walk(base_url, topdown=True):
        dirs[:] = sorted(d for d in dirs if d not in prune_names)
        for name in sorted(files, key=lambda value: value.lower()):
            if name.lower().endswith(".md"):
                yield Path(root) / name


def relpath(path: Path, base_url: Path) -> str:
    return path.resolve(strict=False).relative_to(base_url.resolve(strict=False)).as_posix()


def find_root_readme(base_url: Path) -> Optional[Path]:
    for candidate in ("README.md", "Readme.md", "readme.md"):
        path = base_url / candidate
        if path.is_file():
            return path
    return None


def match_filters(
    path: Path,
    base_url: Path,
    global_include: list[str],
    global_exclude: list[str],
    local_include: Optional[list[str]] = None,
    local_exclude: Optional[list[str]] = None,
) -> bool:
    rel = relpath(path, base_url)
    base = path.name
    combined_include = split_patterns(global_include + (local_include or []))
    combined_exclude = split_patterns(global_exclude + (local_exclude or []))
    if combined_include and not pattern_matches(rel, base, combined_include):
        return False
    if combined_exclude and pattern_matches(rel, base, combined_exclude):
        return False
    return True


def collect_auto_sections(
    base_url: Path,
    build: dict[str, Any],
    seen: Optional[set[str]] = None,
) -> list[SectionPlan]:
    prune_names = set(as_list(build.get("prune_dirs")) or PRUNE_NAMES)
    include = split_patterns(as_list(build.get("include")))
    exclude = split_patterns(as_list(build.get("exclude")))
    plans: list[SectionPlan] = []
    local_seen = seen if seen is not None else set()

    def add(path: Path) -> None:
        key = str(path.resolve(strict=False)).lower()
        if key in local_seen:
            return
        if not match_filters(path, base_url, include, exclude):
            return
        local_seen.add(key)
        plans.append(SectionPlan(kind="file", label=relpath(path, base_url), source_path=path, relpath=relpath(path, base_url)))

    readme = find_root_readme(base_url)
    if readme:
        add(readme)

    docs_dir = base_url / "docs"
    if docs_dir.is_dir():
        for path in iter_markdown_files(docs_dir, prune_names):
            add(path)

    for path in sorted(base_url.glob("*.md"), key=lambda item: item.name.lower()):
        if path.name.lower() == "readme.md":
            continue
        add(path)

    for path in iter_markdown_files(base_url, prune_names):
        relative = relpath(path, base_url)
        if Path(relative).parts[0] == "docs" or "/" not in relative:
            continue
        add(path)
    return plans


def collect_glob_section(
    base_url: Path,
    build: dict[str, Any],
    section: dict[str, Any],
    seen: set[str],
) -> list[SectionPlan]:
    prune_names = set(as_list(build.get("prune_dirs")) or PRUNE_NAMES)
    pattern = str(section.get("pattern") or section.get("glob") or "")
    if not pattern:
        raise CliError("glob section requires 'pattern'")
    root_only = coerce_bool(section.get("root_only"), False)
    min_depth = section.get("min_depth")
    max_depth = section.get("max_depth")
    include = split_patterns(as_list(build.get("include")))
    exclude = split_patterns(as_list(build.get("exclude")))
    local_include = split_patterns(as_list(section.get("include")))
    local_exclude = split_patterns(as_list(section.get("exclude")))
    matched: list[SectionPlan] = []
    for path in iter_markdown_files(base_url, prune_names):
        relative = relpath(path, base_url)
        depth = len(Path(relative).parts) - 1
        if root_only and "/" in relative:
            continue
        if min_depth is not None and depth < int(min_depth):
            continue
        if max_depth is not None and depth > int(max_depth):
            continue
        if not fnmatch(relative.lower(), pattern.lower()) and not fnmatch(path.name.lower(), pattern.lower()):
            continue
        if not match_filters(path, base_url, include, exclude, local_include, local_exclude):
            continue
        key = str(path.resolve(strict=False)).lower()
        if key in seen:
            continue
        seen.add(key)
        matched.append(SectionPlan(kind="file", label=relative, source_path=path, relpath=relative))
    return matched


def load_text(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="ignore")


def pick_title(metadata: dict[str, str], fallback: str) -> str:
    for key in ("title", "og:title", "twitter:title"):
        value = metadata.get(key, "").strip()
        if value:
            return value
    return fallback


def extract_html_metadata(html_text: str, url: str) -> dict[str, str]:
    metadata: dict[str, str] = {"source_url": url}
    if BeautifulSoup is None:
        title_match = re.search(r"<title[^>]*>(.*?)</title>", html_text, re.IGNORECASE | re.DOTALL)
        if title_match:
            metadata["title"] = re.sub(r"\s+", " ", title_match.group(1)).strip()
        desc_match = re.search(
            r'<meta[^>]+(?:name|property)=["\'](?:description|og:description|twitter:description)["\'][^>]+content=["\']([^"\']+)["\']',
            html_text,
            re.IGNORECASE,
        )
        if desc_match:
            metadata["description"] = desc_match.group(1).strip()
        return metadata

    parser = "lxml" if HAS_LXML else "html.parser"
    soup = BeautifulSoup(html_text, parser)
    if soup.title and soup.title.string:
        metadata["title"] = soup.title.get_text(" ", strip=True)
    for meta in soup.find_all("meta"):
        name = (meta.get("name") or meta.get("property") or "").strip().lower()
        content = (meta.get("content") or "").strip()
        if name and content and name not in metadata:
            metadata[name] = content
    return metadata


def score_content_node(node: Any) -> float:
    text = node.get_text(" ", strip=True)
    if not text:
        return 0.0
    links = node.find_all("a")
    link_text = sum(len(link.get_text(" ", strip=True)) for link in links)
    paragraphs = len(node.find_all("p"))
    headings = len(node.find_all(["h1", "h2", "h3"]))
    lists = len(node.find_all(["ul", "ol"]))
    attrs = " ".join(
        [
            str(node.get("id") or ""),
            " ".join(node.get("class") or []),
        ]
    ).lower()
    bonus = 0
    if node.name in {"article", "main"}:
        bonus += 900
    if any(keyword in attrs for keyword in ["content", "article", "main", "post", "entry", "markdown", "docs"]):
        bonus += 500
    penalty = min(link_text, len(text)) * 0.35
    return len(text) + paragraphs * 80 + headings * 180 + lists * 60 + bonus - penalty


def extract_main_html(html_text: str) -> str:
    if BeautifulSoup is None:
        return html_text
    parser = "lxml" if HAS_LXML else "html.parser"
    soup = BeautifulSoup(html_text, parser)
    for tag in soup(["script", "style", "noscript", "svg", "form", "iframe", "button", "nav", "header", "footer", "aside"]):
        tag.decompose()

    selectors = [
        "article",
        "main",
        "[role='main']",
        ".markdown-body",
        ".article",
        ".article-body",
        ".entry-content",
        ".post-content",
        ".main-content",
        ".content",
        ".docs",
        "#content",
        "#main",
    ]
    candidates: list[Any] = []
    for selector in selectors:
        candidates.extend(soup.select(selector))
    if not candidates:
        candidates = [
            node
            for node in soup.find_all(["article", "main", "section", "div"])
            if len(node.get_text(" ", strip=True)) >= 400
        ]
    if not candidates:
        body = soup.body or soup
        return str(body)
    best = max(candidates, key=score_content_node)
    best_soup = BeautifulSoup(str(best), parser)
    for tag in best_soup(["nav", "footer", "header", "aside", "script", "style", "noscript", "svg", "form"]):
        tag.decompose()
    return str(best_soup)


def fetch_url(
    url: str,
    cache_dir: Path,
    *,
    use_cache: bool,
    debug: bool,
) -> tuple[str, dict[str, str], Path]:
    if not REMOTE_RE.match(url):
        raise CliError(f"URL must start with http:// or https://: {url}")
    cache_root = cache_dir / "http"
    cache_root.mkdir(parents=True, exist_ok=True)
    key = sha256_text(url)
    html_path = cache_root / f"{key}.html"
    meta_path = cache_root / f"{key}.json"
    if use_cache and html_path.exists() and meta_path.exists():
        if debug:
            eprint(f"[cache] http hit {url}")
        return load_text(html_path), json.loads(load_text(meta_path)), html_path

    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": "PapyrAI/2 (+https://github.com/Caripson/PapyrAI)",
            "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            body = response.read()
            charset = response.headers.get_content_charset() or "utf-8"
            html_text = body.decode(charset, errors="ignore")
    except Exception as exc:
        if use_cache and html_path.exists() and meta_path.exists():
            eprint(f"Warning: using cached copy for {url}: {exc}")
            return load_text(html_path), json.loads(load_text(meta_path)), html_path
        raise CliError(f"Failed to fetch URL: {url} ({exc})") from exc

    metadata = extract_html_metadata(html_text, url)
    html_path.write_text(html_text, encoding="utf-8")
    meta_path.write_text(json.dumps(metadata, indent=2, ensure_ascii=False), encoding="utf-8")
    return html_text, metadata, html_path


def convert_html_to_markdown(html_text: str) -> str:
    proc = run_command(
        ["pandoc", "--from=html", "--to=gfm", "--wrap=none", "--quiet"],
        input_text=html_text,
    )
    return proc.stdout or ""


def make_url_meta_markdown(url: str, metadata: dict[str, str]) -> str:
    title = pick_title(metadata, "Imported Page")
    description = ""
    for key in ("description", "og:description", "twitter:description"):
        value = metadata.get(key, "").strip()
        if value:
            description = value
            break
    lines = [f"# {title}", ""]
    if description:
        lines.extend([description, ""])
    lines.append(f"_Source: {url}_")
    return "\n".join(lines).strip() + "\n"


def make_url_markdown(
    url: str,
    cache_dir: Path,
    *,
    use_cache: bool,
    debug: bool,
) -> str:
    html_text, metadata, _ = fetch_url(url, cache_dir, use_cache=use_cache, debug=debug)
    cache_root = cache_dir / "rendered"
    cache_root.mkdir(parents=True, exist_ok=True)
    key = sha256_text(json.dumps({"url": url, "mode": "body"}, sort_keys=True))
    cache_path = cache_root / f"{key}.md"
    if use_cache and cache_path.exists():
        if debug:
            eprint(f"[cache] markdown hit {url}")
        return load_text(cache_path)
    main_html = extract_main_html(html_text)
    body_md = convert_html_to_markdown(main_html)
    host = urllib.parse.urlparse(url).netloc or url
    title = pick_title(metadata, f"Imported from {host}")
    lines = [f"# {title}", "", f"_Source: {url}_", "", body_md.strip(), ""]
    rendered = "\n".join(lines)
    cache_path.write_text(rendered, encoding="utf-8")
    return rendered


def badge_like(url: str) -> bool:
    lower = url.lower()
    return bool(BADGE_HOST_RE.search(lower) or lower.endswith(".svg") or lower.endswith(".png"))


def clean_markdown_text(text: str, keep_badges: bool, keep_emoji: bool) -> str:
    if not keep_badges:
        def strip_badge_link(match: re.Match[str]) -> str:
            url = match.group(1)
            return "" if badge_like(url) else match.group(0)

        text = re.sub(r"\[!\[[^\]]*\]\((https?://[^)\s]+)\)\]\([^)]*\)", strip_badge_link, text)
        text = re.sub(r"!\[[^\]]*\]\((https?://[^)\s]+)\)", strip_badge_link, text)
        text = re.sub(
            r"<img\b[^>]*\bsrc=[\"'](https?://[^\"'\s>]+)[\"'][^>]*>",
            strip_badge_link,
            text,
            flags=re.IGNORECASE,
        )
        text = re.sub(
            r"^[ \t]*\[[^\]]+\]:[ \t]*(https?://\S+)[ \t]*$",
            strip_badge_link,
            text,
            flags=re.MULTILINE,
        )
    if not keep_emoji:
        text = EMOJI_RE.sub("", text)
    text = re.sub(r"\n{3,}", "\n\n", text.strip()) + "\n"
    return text


def cached_clean_markdown(
    section: SectionPlan,
    build: dict[str, Any],
    cache_dir: Path,
) -> str:
    if section.content is not None:
        return clean_markdown_text(section.content, build["keep_badges"], build["keep_emoji"])
    assert section.source_path is not None
    source = section.source_path
    text = load_text(source)
    stat = source.stat()
    payload = {
        "path": str(source.resolve(strict=False)),
        "mtime_ns": stat.st_mtime_ns,
        "size": stat.st_size,
        "keep_badges": build["keep_badges"],
        "keep_emoji": build["keep_emoji"],
    }
    key = sha256_text(json.dumps(payload, sort_keys=True))
    cache_path = cache_dir / "clean" / f"{key}.md"
    if not build.get("no_cache") and cache_path.exists():
        if build.get("debug"):
            eprint(f"[cache] clean hit {section.label}")
        return load_text(cache_path)
    cleaned = clean_markdown_text(text, build["keep_badges"], build["keep_emoji"])
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(cleaned, encoding="utf-8")
    return cleaned


def image_candidates(text: str) -> list[str]:
    found = [match.group(1).strip() for match in MARKDOWN_IMAGE_RE.finditer(text)]
    found.extend(match.group(1).strip() for match in HTML_IMAGE_RE.finditer(text))
    return dedupe(found)


def resolve_local_asset(asset: str, source_dir: Path, base_url: Path) -> Optional[Path]:
    parsed = urllib.parse.urlparse(asset)
    raw_path = urllib.parse.unquote(parsed.path or asset)
    if not raw_path or REMOTE_RE.match(asset):
        return None
    candidates: list[Path] = []
    asset_path = Path(raw_path)
    if asset_path.is_absolute():
        candidates.append(asset_path)
    else:
        candidates.append((source_dir / asset_path).resolve(strict=False))
        candidates.append((base_url / asset_path).resolve(strict=False))
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return None


def run_preflight(sections: list[SectionPlan], base_url: Path) -> dict[str, Any]:
    warnings: list[dict[str, Any]] = []
    duplicate_h1: dict[str, list[str]] = {}
    for section in sections:
        text = section.content if section.content is not None else load_text(section.source_path) if section.source_path else ""
        if not text.strip():
            warnings.append(
                {
                    "severity": "error",
                    "kind": "empty-section",
                    "section": section.label,
                    "message": "Section is empty",
                }
            )
            continue
        for match in HEADING_RE.finditer(text):
            level = len(match.group(1))
            heading = re.sub(r"\s+", " ", match.group(2)).strip()
            if level == 1 and heading:
                key = heading.lower()
                duplicate_h1.setdefault(key, []).append(section.label)
        if section.source_path:
            source_dir = section.source_path.parent
            for asset in image_candidates(text):
                if REMOTE_RE.match(asset):
                    warnings.append(
                        {
                            "severity": "warning",
                            "kind": "remote-image",
                            "section": section.label,
                            "asset": asset,
                            "message": "Remote image will be omitted unless allowed",
                        }
                    )
                    continue
                if not resolve_local_asset(asset, source_dir, base_url):
                    warnings.append(
                        {
                            "severity": "error",
                            "kind": "missing-image",
                            "section": section.label,
                            "asset": asset,
                            "message": f"Missing local image: {asset}",
                        }
                    )
    for heading, locations in duplicate_h1.items():
        if len(locations) > 1:
            warnings.append(
                {
                    "severity": "warning",
                    "kind": "duplicate-h1",
                    "heading": heading,
                    "sections": locations,
                    "message": f"Duplicate H1 heading appears in {len(locations)} sections",
                }
            )
    counts = {
        "errors": sum(1 for item in warnings if item["severity"] == "error"),
        "warnings": sum(1 for item in warnings if item["severity"] == "warning"),
    }
    return {"counts": counts, "warnings": warnings}


def build_cover_section(document: dict[str, Any]) -> Optional[SectionPlan]:
    if not coerce_bool(document.get("title_page"), True):
        return None
    title = (document.get("title") or "").strip()
    subtitle = (document.get("subtitle") or "").strip()
    author = document.get("author")
    date = document.get("date")
    logo = document.get("logo")
    if not any([title, subtitle, author, date, logo]):
        return None
    lines = ["::: {.title-page}", ""]
    if logo:
        lines.extend([f"![]({logo})", ""])
    if title:
        lines.append(f"# {title} {{.unnumbered .unlisted}}")
        lines.append("")
    if subtitle:
        lines.append(f"## {subtitle} {{.unnumbered .unlisted}}")
        lines.append("")
    if author:
        lines.append(str(author))
        lines.append("")
    if date:
        lines.append(str(date))
        lines.append("")
    lines.append(":::")
    return SectionPlan(kind="generated", label="[cover]", content="\n".join(lines).strip() + "\n")


def resolve_sections(config: dict[str, Any], build: dict[str, Any], document: dict[str, Any], base_url: Path, cache_dir: Path) -> list[SectionPlan]:
    raw_sections = as_list(config.get("sections"))
    plans: list[SectionPlan] = []
    seen: set[str] = set()
    cover = build_cover_section(document)
    if cover:
        plans.append(cover)

    if not raw_sections and coerce_bool(build.get("all"), False):
        raw_sections = [{"type": "auto"}]

    include = split_patterns(as_list(build.get("include")))
    exclude = split_patterns(as_list(build.get("exclude")))

    for raw in raw_sections:
        if isinstance(raw, str):
            raw = {"type": raw}
        if not isinstance(raw, dict):
            raise CliError("Each section must be a mapping or shorthand string")
        section_type = str(raw.get("type") or "").strip().lower()
        if not section_type:
            raise CliError("Section is missing 'type'")

        if section_type == "auto":
            plans.extend(collect_auto_sections(base_url, build, seen))
            continue
        if section_type == "intro":
            title = raw.get("title") or "Introduction"
            text = raw.get("text") or ""
            plans.append(SectionPlan(kind="generated", label="[intro]", content=f"# {title}\n\n{text}\n"))
            continue
        if section_type == "credits":
            title = raw.get("title") or "Credits"
            text = raw.get("text") or ""
            plans.append(SectionPlan(kind="generated", label="[credits]", content=f"# {title}\n\n{text}\n"))
            continue
        if section_type == "markdown":
            label = raw.get("label") or "[markdown]"
            plans.append(SectionPlan(kind="generated", label=str(label), content=str(raw.get("content") or "")))
            continue
        if section_type == "url-meta":
            url = str(raw.get("url") or "").strip()
            if not url:
                raise CliError("url-meta section requires 'url'")
            html_text, metadata, _ = fetch_url(url, cache_dir, use_cache=not build.get("no_cache"), debug=build.get("debug", False))
            _ = html_text  # fetched for cache parity and validation
            plans.append(SectionPlan(kind="generated", label="[url-meta]", content=make_url_meta_markdown(url, metadata), url=url))
            continue
        if section_type == "url":
            url = str(raw.get("url") or "").strip()
            if not url:
                raise CliError("url section requires 'url'")
            rendered = make_url_markdown(url, cache_dir, use_cache=not build.get("no_cache"), debug=build.get("debug", False))
            plans.append(SectionPlan(kind="generated", label="[url]", content=rendered, url=url))
            continue
        if section_type == "readme":
            readme = find_root_readme(base_url)
            if readme and match_filters(readme, base_url, include, exclude):
                key = str(readme.resolve(strict=False)).lower()
                if key not in seen:
                    seen.add(key)
                    plans.append(SectionPlan(kind="file", label=relpath(readme, base_url), source_path=readme, relpath=relpath(readme, base_url)))
            elif coerce_bool(raw.get("required"), False):
                raise CliError("README.md section requested but no root README found")
            continue
        if section_type == "file":
            value = raw.get("path") or raw.get("file")
            if not value:
                raise CliError("file section requires 'path'")
            path = normpath(str(value), base_url)
            if not path.is_file():
                raise CliError(f"Section file not found: {path}")
            if path.suffix.lower() != ".md":
                raise CliError(f"Section file must be markdown: {path}")
            if not match_filters(path, base_url, include, exclude, split_patterns(as_list(raw.get("include"))), split_patterns(as_list(raw.get("exclude")))):
                continue
            key = str(path.resolve(strict=False)).lower()
            if key in seen:
                continue
            seen.add(key)
            plans.append(SectionPlan(kind="file", label=relpath(path, base_url), source_path=path, relpath=relpath(path, base_url)))
            continue
        if section_type == "glob":
            plans.extend(collect_glob_section(base_url, build, raw, seen))
            continue
        raise CliError(f"Unsupported section type: {section_type}")

    return plans


def resource_dirs(base_url: Path, document: dict[str, Any], build: dict[str, Any]) -> list[Path]:
    prune_names = set(as_list(build.get("prune_dirs")) or PRUNE_NAMES)
    dirs: list[Path] = [base_url]
    for root, subdirs, _files in os.walk(base_url, topdown=True):
        subdirs[:] = sorted(d for d in subdirs if d not in prune_names)
        dirs.append(Path(root))
    logo = document.get("logo")
    if logo:
        dirs.append(Path(logo).resolve(strict=False).parent)
    unique: list[Path] = []
    seen: set[str] = set()
    for path in dirs:
        key = str(path.resolve(strict=False))
        if key not in seen:
            seen.add(key)
            unique.append(path.resolve(strict=False))
    return unique


def write_header_tex(path: Path) -> None:
    path.write_text(
        textwrap.dedent(
            r"""
            % Auto-generated by PapyrAI
            \usepackage{graphicx}
            \usepackage{fvextra}
            \usepackage[hyphens]{url}
            \usepackage{hyperref}
            \hypersetup{breaklinks=true}
            \Urlmuskip=0mu plus 1mu\relax
            \DefineVerbatimEnvironment{Highlighting}{Verbatim}{
              breaklines, breakanywhere, commandchars=\\\{\}, fontsize=\small, numbers=left, numbersep=3pt
            }
            \RecustomVerbatimEnvironment{verbatim}{Verbatim}{
              breaklines, breakanywhere, fontsize=\small
            }
            \setlength{\emergencystretch}{3em}
            """
        ).strip()
        + "\n",
        encoding="utf-8",
    )


def write_lua_filter(path: Path, search_dirs: list[Path], no_images: bool, allow_remote: bool) -> None:
    dirs_lua = "{" + ", ".join(json.dumps(str(item), ensure_ascii=False) for item in search_dirs) + "}"
    if no_images:
        body = textwrap.dedent(
            """
            function Image(el)
              if el.caption and #el.caption > 0 then
                return pandoc.Emph(el.caption)
              end
              return {}
            end
            function RawInline(el)
              if el.format:lower() == "html" and el.text:match("<%s*img[%s/>]") then
                return {}
              end
            end
            """
        )
    else:
        body = textwrap.dedent(
            f"""
            local search_dirs = {dirs_lua}
            local allow_remote = {str(bool(allow_remote)).lower()}

            local function exists(path)
              local fh = io.open(path, "rb")
              if fh then
                fh:close()
                return true
              end
              return false
            end

            local function resolve(src)
              if exists(src) then
                return src
              end
              for _,dir in ipairs(search_dirs) do
                local candidate = (dir .. "/" .. src):gsub("//+", "/")
                if exists(candidate) then
                  return candidate
                end
              end
              return nil
            end

            function Image(el)
              local src = el.src or ""
              if src:match("^https?://") then
                if allow_remote then
                  return el
                end
                if el.caption and #el.caption > 0 then
                  return pandoc.Emph(el.caption)
                end
                return {{}}
              end
              local resolved = resolve(src)
              if resolved then
                el.src = resolved
                return el
              end
              if el.caption and #el.caption > 0 then
                return pandoc.Emph(el.caption)
              end
              return {{}}
            end

            function RawInline(el)
              if el.format:lower() == "html" and el.text:match("<%s*img[%s/>]") and not allow_remote then
                return {{}}
              end
            end
            """
        ).replace("return {{}}", "return {}")
    path.write_text(body.strip() + "\n", encoding="utf-8")


def write_screen_css(path: Path) -> None:
    path.write_text(
        textwrap.dedent(
            """
            body {
              font-family: "Georgia", serif;
              line-height: 1.55;
              font-size: 12pt;
              margin: 2rem auto;
              max-width: 52rem;
              color: #1f1f1f;
            }
            .title-page {
              text-align: center;
              margin-top: 8rem;
              page-break-after: always;
            }
            .title-page img {
              max-width: 220px;
              max-height: 220px;
              margin: 0 auto 2rem auto;
            }
            h1, h2, h3, h4 {
              font-family: "Helvetica Neue", Arial, sans-serif;
            }
            code, pre {
              font-family: "Fira Code", "JetBrains Mono", monospace;
              white-space: pre-wrap;
              word-break: break-word;
            }
            img {
              max-width: 100%;
              height: auto;
            }
            """
        ).strip()
        + "\n",
        encoding="utf-8",
    )


def materialize_sections(
    temp_root: Path,
    sections: list[SectionPlan],
    build: dict[str, Any],
    cache_dir: Path,
) -> list[Path]:
    section_root = temp_root / "sections"
    section_root.mkdir(parents=True, exist_ok=True)
    output_paths: list[Path] = []
    for index, section in enumerate(sections, start=1):
        if section.relpath:
            dest = section_root / section.relpath
        else:
            dest = section_root / f"{index:04d}-{slugify(section.label.strip('[]') or 'section')}.md"
        dest.parent.mkdir(parents=True, exist_ok=True)
        cleaned = cached_clean_markdown(section, build, cache_dir)
        dest.write_text(cleaned, encoding="utf-8")
        output_paths.append(dest)
    return output_paths


def write_metadata_file(path: Path, document: dict[str, Any]) -> None:
    payload: dict[str, Any] = {}
    for key in ("title", "subtitle", "author", "date", "lang", "keywords"):
        value = document.get(key)
        if value:
            payload[key] = value
    payload.update(document.get("variables") or {})
    if yaml is None:
        path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    else:
        path.write_text(yaml.safe_dump(payload, sort_keys=False, allow_unicode=True), encoding="utf-8")


def build_pandoc_command(
    inputs: list[Path],
    build: dict[str, Any],
    document: dict[str, Any],
    temp_root: Path,
    base_url: Path,
    output_path: Path,
) -> tuple[list[str], Optional[list[str]]]:
    search_dirs = resource_dirs(base_url, document, build)
    header_tex = temp_root / "header.tex"
    lua_filter = temp_root / "verify_images.lua"
    metadata_file = temp_root / "metadata.yaml"
    screen_css = temp_root / "screen.css"
    write_header_tex(header_tex)
    write_lua_filter(lua_filter, search_dirs, build["no_images"], build.get("allow_remote_images", False))
    write_metadata_file(metadata_file, document)
    if build.get("pdf_engine") == "wkhtmltopdf":
        write_screen_css(screen_css)

    cmd = [
        "pandoc",
        "--standalone",
        "--file-scope",
        f"--from={DEFAULT_MARKDOWN_EXTENSIONS}",
        f"--highlight-style={build['highlight_style']}",
        f"--lua-filter={lua_filter}",
        f"--metadata-file={metadata_file}",
        f"--resource-path={os.pathsep.join(str(item) for item in search_dirs)}",
    ]
    if build.get("pdf_engine") != "wkhtmltopdf":
        cmd.append(f"--include-in-header={header_tex}")
    if document.get("toc"):
        cmd.append("--toc")
        if document.get("toc_title"):
            cmd.extend(["--metadata", f"toc-title={document['toc_title']}"])
    if document.get("number_sections"):
        cmd.append("--number-sections")
    if build.get("template"):
        cmd.extend(["--template", str(build["template"])])
    for css_path in as_list(build.get("css")):
        cmd.extend(["--css", str(css_path)])
    if build.get("pdf_engine") == "wkhtmltopdf":
        cmd.extend(["--css", str(screen_css)])
        cmd.extend(["--pdf-engine-opt=--enable-local-file-access"])
    extra_args = [str(item) for item in as_list(build.get("extra_args"))]
    cmd.extend(extra_args)

    if build.get("pdf_engine") == "tectonic":
        tex_output = temp_root / "combined.tex"
        cmd.extend(["--to=latex", "-o", str(tex_output)])
        cmd.extend(str(item) for item in inputs)
        tectonic_cmd = ["tectonic", f"--outdir={temp_root}", str(tex_output)]
        return cmd, tectonic_cmd

    if build.get("pdf_engine"):
        cmd.append(f"--pdf-engine={build['pdf_engine']}")
    cmd.extend(["-o", str(output_path)])
    cmd.extend(str(item) for item in inputs)
    return cmd, None


def plan_summary(
    config: dict[str, Any],
    build: dict[str, Any],
    document: dict[str, Any],
    base_url: Path,
    sections: list[SectionPlan],
    preflight: dict[str, Any],
) -> dict[str, Any]:
    return {
        "config_path": config.get("runtime", {}).get("config_path"),
        "profiles": config.get("runtime", {}).get("profiles", []),
        "base_url": str(base_url),
        "output": build.get("output"),
        "build": {
            key: build.get(key)
            for key in (
                "pdf_engine",
                "highlight_style",
                "cache_dir",
                "no_images",
                "allow_remote_images",
                "keep_badges",
                "keep_emoji",
                "strict",
                "keep_temp",
            )
        },
        "document": {
            key: document.get(key)
            for key in (
                "title",
                "subtitle",
                "author",
                "date",
                "lang",
                "toc",
                "number_sections",
                "title_page",
                "logo",
            )
        },
        "sections": [
            {
                "kind": section.kind,
                "label": section.label,
                "source": str(section.source_path) if section.source_path else None,
                "url": section.url,
            }
            for section in sections
        ],
        "preflight": preflight,
    }


def build_document(config: dict[str, Any], *, quiet: bool = False) -> dict[str, Any]:
    build, document, base_url, cache_dir = resolve_effective_build(config)
    if not base_url.is_dir():
        raise CliError(f"Base path not found: {base_url}")
    cache_dir.mkdir(parents=True, exist_ok=True)

    sections = resolve_sections(config, build, document, base_url, cache_dir)
    if not sections:
        raise CliError("No markdown content collected")
    preflight = run_preflight(sections, base_url)
    summary = plan_summary(config, build, document, base_url, sections, preflight)

    if build.get("dry_run") or build.get("preflight_only") or build.get("dump_metadata"):
        requested_engine = build.get("pdf_engine")
        if requested_engine:
            build["pdf_engine"] = requested_engine
        else:
            build["pdf_engine"] = detect_pdf_engine()
        summary = plan_summary(config, build, document, base_url, sections, preflight)
        print(json.dumps(summary, indent=2, ensure_ascii=False))
        if build.get("strict") and preflight["counts"]["errors"]:
            raise SystemExit(2)
        return summary

    pdf_engine = detect_pdf_engine(build.get("pdf_engine"))
    if pdf_engine is None:
        raise CliError("No PDF engine found (tectonic, wkhtmltopdf, xelatex, pdflatex)")
    build["pdf_engine"] = pdf_engine

    if build.get("strict") and preflight["counts"]["errors"]:
        raise CliError(f"Preflight failed with {preflight['counts']['errors']} error(s)")

    output_path = Path(build["output"])
    output_path.parent.mkdir(parents=True, exist_ok=True)
    temp_root_dir = base_url if build.get("pdf_engine") == "tectonic" else None
    temp_root_path = Path(tempfile.mkdtemp(prefix=".papyrai-" if temp_root_dir else "papyrai-", dir=str(temp_root_dir) if temp_root_dir else None))

    try:
        materialized = materialize_sections(temp_root_path, sections, build, cache_dir)
        break_md = temp_root_path / "___BREAK___.md"
        break_md.write_text("\n\n<div style=\"page-break-after: always;\"></div>\n\n\\newpage\n\n", encoding="utf-8")
        inputs: list[Path] = []
        for index, section_path in enumerate(materialized):
            inputs.append(section_path)
            if index < len(materialized) - 1:
                inputs.append(break_md)

        pandoc_cmd, tectonic_cmd = build_pandoc_command(inputs, build, document, temp_root_path, base_url, output_path)
        if not quiet:
            eprint(f"Including {len(sections)} sections (base: {base_url})")
            for section in sections:
                eprint(f" - {section.label}")
            eprint(f"Building PDF -> {output_path} (engine: {build['pdf_engine']})")
            if preflight["warnings"]:
                eprint(
                    f"Preflight: {preflight['counts']['errors']} error(s), {preflight['counts']['warnings']} warning(s)"
                )
        if build.get("debug"):
            eprint("[pandoc]", " ".join(pandoc_cmd))
        run_command(pandoc_cmd, cwd=base_url)
        if tectonic_cmd:
            if build.get("debug"):
                eprint("[tectonic]", " ".join(tectonic_cmd))
            run_command(tectonic_cmd, cwd=base_url)
            built_pdf = temp_root_path / "combined.pdf"
            if not built_pdf.exists():
                raise CliError("tectonic did not produce combined.pdf")
            shutil.move(str(built_pdf), str(output_path))
        if not quiet:
            eprint(f"Done: {output_path}")
            eprint(f"Temp dir: {temp_root_path}")
        summary["temp_dir"] = str(temp_root_path)
        summary["output"] = str(output_path)
        summary["preflight"] = preflight
        return summary
    finally:
        if not build.get("keep_temp") and temp_root_path.exists():
            shutil.rmtree(temp_root_path, ignore_errors=True)


def fetch_sitemap_source(sitemap: str, temp_dir: Path) -> Path:
    target = temp_dir / "sitemap.xml"
    if REMOTE_RE.match(sitemap):
        request = urllib.request.Request(sitemap, headers={"User-Agent": "PapyrAI/2"})
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                target.write_bytes(response.read())
        except Exception as exc:
            raise CliError(f"Failed to fetch sitemap: {sitemap} ({exc})") from exc
    else:
        source = normpath(sitemap)
        if not source.is_file():
            raise CliError(f"Sitemap file not found: {source}")
        shutil.copyfile(source, target)
    return target


def parse_sitemap_bytes(data: bytes, *, limit: Optional[int]) -> list[str]:
    def fetch_xml(url: str) -> bytes:
        with urllib.request.urlopen(url, timeout=30) as response:
            return response.read()

    def inner(raw: bytes) -> list[str]:
        try:
            root = ET.fromstring(raw)
        except ET.ParseError as exc:
            raise CliError(f"Invalid sitemap XML: {exc}") from exc
        tag = root.tag.split("}")[-1].lower()
        urls: list[str] = []
        if tag == "urlset":
            for loc in root.findall(".//{*}loc"):
                if loc.text and loc.text.strip():
                    urls.append(loc.text.strip())
        elif tag == "sitemapindex":
            for loc in root.findall(".//{*}loc"):
                if not (loc.text and loc.text.strip()):
                    continue
                try:
                    urls.extend(inner(fetch_xml(loc.text.strip())))
                except Exception as exc:
                    eprint(f"Warning: failed to read nested sitemap {loc.text.strip()}: {exc}")
        else:
            raise CliError("Unsupported sitemap root element")
        return urls

    deduped = dedupe(inner(data))
    if limit is not None:
        deduped = deduped[:limit]
    return deduped


def derive_rel_dir(url: str) -> str:
    parsed = urllib.parse.urlparse(url)
    segments = [segment for segment in urllib.parse.unquote(parsed.path).split("/") if segment not in {"", ".", ".."}]
    cleaned = [slugify(segment, "segment") for segment in segments if slugify(segment, "")]
    if not cleaned:
        cleaned = [slugify(parsed.netloc or "root", "root")]
    return "/".join(cleaned)


def filename_from_url(url: str, cache_dir: Path, debug: bool) -> tuple[str, str]:
    html_text, metadata, _ = fetch_url(url, cache_dir, use_cache=True, debug=debug)
    title = pick_title(metadata, "")
    if not title:
        parsed = urllib.parse.urlparse(url)
        segments = [segment for segment in urllib.parse.unquote(parsed.path).split("/") if segment not in {"", ".", ".."}]
        title = segments[-1] if segments else parsed.netloc or "page"
    base = slugify(title, "page")
    _ = html_text
    return base, title


def unique_outfile(directory: Path, base: str, reserved: set[str]) -> Path:
    candidate = directory / f"{base}.pdf"
    counter = 2
    while str(candidate) in reserved or candidate.exists():
        candidate = directory / f"{base}__{counter}.pdf"
        counter += 1
    reserved.add(str(candidate))
    return candidate


def append_report(report_path: Path, record: dict[str, Any]) -> None:
    report_path.parent.mkdir(parents=True, exist_ok=True)
    if report_path.suffix.lower() == ".csv":
        exists = report_path.exists()
        with report_path.open("a", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=REPORT_FIELDS, extrasaction="ignore")
            if not exists:
                writer.writeheader()
            writer.writerow(record)
    else:
        with report_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")


def run_batch(config: dict[str, Any]) -> dict[str, Any]:
    build, document, base_url, cache_dir = resolve_effective_build(config)
    batch = config.get("batch", {})
    sitemap = batch.get("sitemap")
    outdir = batch.get("outdir")
    if not sitemap:
        raise CliError("Missing --sitemap")
    if not outdir:
        raise CliError("Missing --outdir")
    outdir_path = normpath(str(outdir))
    outdir_path.mkdir(parents=True, exist_ok=True)
    temp_root = Path(tempfile.mkdtemp(prefix="papyrai-batch-"))
    report_path = normpath(str(batch.get("report")), outdir_path) if batch.get("report") else None
    jobs = int(batch.get("jobs") or 1)
    retries = int(batch.get("retries") or 0)
    resume = coerce_bool(batch.get("resume"), False)
    fail_fast = coerce_bool(batch.get("fail_fast"), False)
    if not config.get("build", {}).get("base_url"):
        base_url = Path(tempfile.mkdtemp(prefix="papyrai-empty-base-"))
    try:
        sitemap_file = fetch_sitemap_source(str(sitemap), temp_root)
        urls = parse_sitemap_bytes(sitemap_file.read_bytes(), limit=batch.get("limit"))
        if not urls:
            raise CliError("No <loc> entries found in sitemap")
        eprint(f"Found {len(urls)} URLs in sitemap")
        reserved: set[str] = set()
        tasks: list[dict[str, Any]] = []
        for url in urls:
            rel_dir = derive_rel_dir(url)
            target_dir = outdir_path / rel_dir
            target_dir.mkdir(parents=True, exist_ok=True)
            file_base, display_title = filename_from_url(url, cache_dir, build.get("debug", False))
            preferred_outfile = target_dir / f"{file_base}.pdf"
            if resume and preferred_outfile.exists():
                reserved.add(str(preferred_outfile))
                record = {
                    "status": "skipped",
                    "url": url,
                    "outfile": str(preferred_outfile),
                    "title": display_title,
                    "reason": "resume-existing-output",
                }
                if report_path:
                    append_report(report_path, record)
                eprint(f"[skip] {url} -> {preferred_outfile}")
                continue
            outfile = unique_outfile(target_dir, file_base, reserved)
            tasks.append({"url": url, "outfile": outfile, "title": display_title})

        results: list[dict[str, Any]] = []
        cancelled = False

        def worker(task: dict[str, Any]) -> dict[str, Any]:
            started = time.time()
            last_error = ""
            for attempt in range(retries + 1):
                try:
                    job_config = copy.deepcopy(config)
                    job_build = job_config.setdefault("build", {})
                    job_build["base_url"] = str(base_url)
                    job_build["output"] = str(task["outfile"])
                    job_config["sections"] = [
                        {"type": "url-meta", "url": task["url"]},
                        {"type": "url", "url": task["url"]},
                    ]
                    job_document = job_config.setdefault("document", {})
                    job_document.setdefault("title", task["title"])
                    summary = build_document(job_config, quiet=True)
                    return {
                        "status": "success",
                        "url": task["url"],
                        "outfile": str(task["outfile"]),
                        "title": task["title"],
                        "elapsed_seconds": round(time.time() - started, 3),
                        "sections": len(summary.get("sections", [])),
                    }
                except Exception as exc:  # noqa: BLE001
                    last_error = str(exc)
                    if attempt < retries:
                        time.sleep(1)
                        continue
            return {
                "status": "failed",
                "url": task["url"],
                "outfile": str(task["outfile"]),
                "title": task["title"],
                "elapsed_seconds": round(time.time() - started, 3),
                "error": last_error,
            }

        with concurrent.futures.ThreadPoolExecutor(max_workers=max(jobs, 1)) as executor:
            task_index = 0
            in_flight: dict[concurrent.futures.Future[dict[str, Any]], dict[str, Any]] = {}
            max_workers = max(jobs, 1)

            while task_index < len(tasks) and len(in_flight) < max_workers:
                task = tasks[task_index]
                task_index += 1
                in_flight[executor.submit(worker, task)] = task

            while in_flight:
                done, _pending = concurrent.futures.wait(
                    in_flight,
                    return_when=concurrent.futures.FIRST_COMPLETED,
                )
                for future in done:
                    _task = in_flight.pop(future)
                    result = future.result()
                    results.append(result)
                    if report_path:
                        append_report(report_path, result)
                    if result["status"] == "success":
                        eprint(f"[ok] {result['url']} -> {result['outfile']}")
                    else:
                        eprint(f"[fail] {result['url']} -> {result['error']}")
                        if fail_fast:
                            cancelled = True
                while not cancelled and task_index < len(tasks) and len(in_flight) < max_workers:
                    task = tasks[task_index]
                    task_index += 1
                    in_flight[executor.submit(worker, task)] = task

        summary = {
            "total": len(urls),
            "queued": len(tasks),
            "success": sum(1 for item in results if item["status"] == "success"),
            "failed": sum(1 for item in results if item["status"] == "failed"),
            "skipped": max(0, len(urls) - len(tasks)),
            "report": str(report_path) if report_path else None,
            "outdir": str(outdir_path),
        }
        eprint(f"Batch complete. Success={summary['success']} Failed={summary['failed']} Skipped={summary['skipped']}")
        if summary["failed"]:
            raise SystemExit(1)
        return summary
    finally:
        shutil.rmtree(temp_root, ignore_errors=True)
        if str(base_url).startswith(tempfile.gettempdir()) and "papyrai-empty-base-" in str(base_url):
            shutil.rmtree(base_url, ignore_errors=True)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="papyrai")
    subparsers = parser.add_subparsers(dest="command", required=True)

    build = subparsers.add_parser("build", help="Build a single PDF from markdown")
    build.add_argument("outfile", nargs="?")
    build.add_argument("--config")
    build.add_argument("--no-config", action="store_true")
    build.add_argument("--manifest")
    build.add_argument("--profile", action="append")
    build.add_argument("--baseURL", "--base-url", dest="base_url")
    build.add_argument("--ALL", dest="do_all", action="store_true")
    build.add_argument("--exclude", action="append")
    build.add_argument("--include", action="append")
    build.add_argument("--no-images", action="store_true")
    build.add_argument("--allow-remote-images", action="store_true")
    build.add_argument("--intro")
    build.add_argument("--url-meta")
    build.add_argument("--url")
    build.add_argument("--credits")
    build.add_argument("--title")
    build.add_argument("--subtitle")
    build.add_argument("--author")
    build.add_argument("--date")
    build.add_argument("--lang")
    build.add_argument("--logo")
    build.add_argument("--no-title-page", action="store_true")
    build.add_argument("--toc", action="store_true")
    build.add_argument("--no-toc", action="store_true")
    build.add_argument("--number-sections", action="store_true")
    build.add_argument("--pdf-engine")
    build.add_argument("--highlight-style")
    build.add_argument("--cache-dir")
    build.add_argument("--no-cache", action="store_true")
    build.add_argument("--keep-badges", action="store_true")
    build.add_argument("--keep-emoji", action="store_true")
    build.add_argument("--keep-temp", action="store_true")
    build.add_argument("--debug", action="store_true")
    build.add_argument("--strict", action="store_true")
    build.add_argument("--dry-run", action="store_true")
    build.add_argument("--preflight-only", action="store_true")
    build.add_argument("--dump-metadata", action="store_true")

    batch = subparsers.add_parser("batch", help="Build PDFs from sitemap URLs")
    batch.add_argument("--config")
    batch.add_argument("--no-config", action="store_true")
    batch.add_argument("--manifest")
    batch.add_argument("--profile", action="append")
    batch.add_argument("--sitemap", required=True)
    batch.add_argument("--outdir", required=True)
    batch.add_argument("--limit", type=int)
    batch.add_argument("--baseURL", "--base-url", dest="base_url")
    batch.add_argument("--jobs", type=int, default=1)
    batch.add_argument("--resume", action="store_true")
    batch.add_argument("--report")
    batch.add_argument("--retries", type=int, default=0)
    batch.add_argument("--fail-fast", action="store_true")
    batch.add_argument("--pdf-engine")
    batch.add_argument("--keep-temp", action="store_true")
    batch.add_argument("--debug", action="store_true")
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        config, _config_path = resolve_config(args, args.command)
        if args.command == "build":
            build_document(config)
        else:
            run_batch(config)
        return 0
    except CliError as exc:
        eprint(f"Error: {exc}")
        return 1
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 1
        return code


if __name__ == "__main__":
    sys.exit(main())
