# playwright-visual-gate

> Zero-LLM-token headless Chromium visual & functional QA gate for mobile (`390×844`) and desktop (`1440×900`) viewports using Playwright.

![License: MIT](https://img.shields.io/badge/License-MIT-047857?style=flat-square)
![Viewports](https://img.shields.io/badge/Viewports-390%C3%97844%20%7C%201440%C3%97900-1d4ed8?style=flat-square)
![Python](https://img.shields.io/badge/Python-3.10%2B-0f172a?style=flat-square)

## What It Checks (Fail-Closed)

- Console errors (`console.error`)
- Uncaught exceptions (`pageerror`)
- HTTP `>= 400` responses
- Horizontal overflow (`document.documentElement.scrollWidth > window.innerWidth`)
- Broken `<img>` elements (`!complete || naturalWidth === 0`)
- Optional Pillow pixel-diff regression checks against baseline PNGs (`--baseline-dir` / `--threshold`)

## Usage

```bash
pip install playwright pillow
playwright install chromium

# Static directory
python3 headless_visual_qa.py --dir ./dist --slug my-app --json

# Live URL
python3 headless_visual_qa.py --url https://example.com --routes / /about --json

# Dev server command
python3 headless_visual_qa.py --cmd "npm run preview -- --port 4173" --url http://127.0.0.1:4173 --slug preview
```

## Exit Codes

- `0` — All viewports and routes passed every gate.
- `1` — One or more gates failed (details printed to `stderr` or JSON output).

## License

MIT — © Greg Duggan
