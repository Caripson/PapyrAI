# PapyrAI

PapyrAI builds polished PDFs from Markdown repositories and imported web pages.
It now supports declarative config, manifest-driven section ordering, output profiles, preflight checks, caching, and batch sitemap exports.

[Project site and quick start](https://caripson.github.io/PapyrAI/)

## What Changed

- `papyrai.yml` / `papyrai.yaml` config autodiscovery
- Manifest-driven section ordering via `--manifest`
- Built-in profiles: `print`, `screen`, `notebooklm`
- Document metadata: title, subtitle, author, date, language, logo, TOC, numbering
- Better include/exclude filters on relative paths and basenames
- Preflight mode with missing-image and duplicate-heading checks
- Incremental cache under `.papyrai-cache/`
- `--dry-run` / `--preflight-only` JSON output for automation
- Batch sitemap mode with `--jobs`, `--resume`, `--report`, `--retries`
- Integration tests for build and batch flows

## Entry Points

```bash
./scripts/build_proml_pdf.sh
./scripts/batch_sitemap_pdfs.sh
```

Both wrappers now delegate to [`scripts/papyrai.py`](scripts/papyrai.py).

## Requirements

Required:

- `python3`
- `pandoc`
- One PDF engine: `tectonic`, `wkhtmltopdf`, `xelatex`, or `pdflatex`
- `PyYAML`

Recommended for better web extraction:

- `beautifulsoup4`
- `lxml`

## Quick Start

Classic repo build:

```bash
./scripts/build_proml_pdf.sh --baseURL . --ALL output.pdf
```

Dry-run the resolved plan instead of rendering:

```bash
./scripts/build_proml_pdf.sh --baseURL . --ALL --dry-run
```

Strict preflight only:

```bash
./scripts/build_proml_pdf.sh --baseURL . --ALL --preflight-only --strict
```

Use the screen profile explicitly:

```bash
./scripts/build_proml_pdf.sh --baseURL . --ALL --profile screen out.pdf
```

## Config

PapyrAI auto-loads `papyrai.yml`, `papyrai.yaml`, `.papyrai.yml`, or `.papyrai.yaml` from the current directory or base repo.
A full example lives in [`papyrai.yml.example`](papyrai.yml.example).

Example:

```yaml
document:
  title: "My Project Book"
  subtitle: "Versioned internal documentation"
  author: "Docs Team"
  date: "2026-03-27"
  toc: true
  number_sections: true
  title_page: true

build:
  profile: print
  cache_dir: .papyrai-cache
  exclude:
    - "docs/drafts/**"
    - "CHANGELOG.md"

sections:
  - type: intro
    text: |
      Internal export for release review.
  - type: auto
  - type: credits
    text: |
      Generated with PapyrAI.
```

## Section Types

Supported section types in config/manifest:

- `auto`
- `intro`
- `credits`
- `readme`
- `file`
- `glob`
- `url-meta`
- `url`
- `markdown`

`auto` preserves the original collection order:

1. root `README.md`
2. `docs/**/*.md`
3. root-level `*.md` excluding `README`
4. remaining markdown recursively

## Manifest Override

Use a manifest to change order without touching the main config:

```bash
./scripts/build_proml_pdf.sh \
  --baseURL . \
  --config ./papyrai.yml \
  --manifest ./release-manifest.yml \
  output.pdf
```

Example manifest:

```yaml
sections:
  - type: intro
    text: "Release candidate export"
  - type: file
    path: README.md
  - type: glob
    pattern: docs/release/**/*.md
  - type: credits
    text: "Prepared by PapyrAI"
```

## Profiles

Built-in profiles:

- `print`: defaults to `tectonic`, TOC on, numbered sections on
- `screen`: defaults to `wkhtmltopdf`, TOC on, numbered sections off
- `notebooklm`: TOC off, numbering off, images off

Config values can override a built-in profile, and CLI profiles can override config defaults.

## Web Import

Single-page import:

```bash
./scripts/build_proml_pdf.sh \
  --baseURL . \
  --url-meta https://example.com/post \
  --url https://example.com/post \
  imported.pdf
```

PapyrAI caches fetched HTML and tries to extract the main article area before converting it to Markdown.

## Batch Sitemap Export

```bash
./scripts/batch_sitemap_pdfs.sh \
  --sitemap ./sitemap.xml \
  --outdir ./exports \
  --jobs 4 \
  --report ./exports/report.jsonl \
  --resume \
  --pdf-engine wkhtmltopdf
```

Batch features:

- one PDF per sitemap URL
- path-preserving export directories
- parallel workers via `--jobs`
- resumable reruns via `--resume`
- append-only JSONL or CSV reporting via `--report`
- retry loop via `--retries`

## Testing

```bash
python3 -m unittest tests.test_papyrai -v
```

The suite covers:

- config/profile resolution
- strict preflight output
- manifest-driven PDF build
- batch export plus resume/report behavior

## Repo Files

- [`scripts/papyrai.py`](scripts/papyrai.py): core implementation
- [`scripts/build_proml_pdf.sh`](scripts/build_proml_pdf.sh): build wrapper
- [`scripts/batch_sitemap_pdfs.sh`](scripts/batch_sitemap_pdfs.sh): batch wrapper
- [`papyrai.yml.example`](papyrai.yml.example): example config
- [`tests/test_papyrai.py`](tests/test_papyrai.py): integration tests
