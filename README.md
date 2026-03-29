# UK AI Exposure By Region

UK occupation data pipeline and static site built from ONS employment data, with optional pay, gender, regional, and LLM-based AI-exposure overlays.

Demo: https://shaune.neocities.org/

## What is in this repo

This GitHub-ready version keeps the public project lean:

- Core UK pipeline scripts
- The built static site in `site/`
- The generated public outputs used by the site:
  - `occupations.csv`
  - `occupations.json`
  - `scores.json`
  - `site/data.json`
- The two top-level ONS workbooks used by the base pipeline:
  - `employmentby4digitsoc1digitindustryatosuk20212024final.xlsx`
  - `soc2020_unit_groups.xlsx`

## What is intentionally not tracked

To keep the repository small and clean, these local-only files are excluded:

- `Data/Raw/` source dumps and optional overlay inputs
- `legacy/` scrape artifacts from the old US workflow
- `pages/` generated markdown pages
- one-off analysis exports such as `occupations_master.csv` and `occupations_analysis.csv`
- alternate score experiment files such as `scores.qwen3.5-9b.json`

The committed `site/data.json` is already built, so the frontend works immediately after clone.

## Features

- Treemap sized by 2024 reported employment at 4-digit SOC level
- Trend layer for 2021 to 2024 employment change
- Pay, gender, regional, industry concentration, and AI-exposure overlays in the committed site payload
- Search, tooltip, and occupation detail panel

## Quick start

```bash
pip install .
python -m http.server 8000 -d site
```

Open `http://localhost:8000`.

## Rebuild the data locally

```bash
python make_csv.py
python process.py
python build_site_data.py
```

Optional scoring:

```bash
python score.py --provider ollama --model nemotron-3-nano:4b
python build_site_data.py
```

## Notes

- `make_csv.py` always uses the top-level APS workbook and will also merge optional overlay files from `Data/Raw/` when they exist locally.
- `process.py` expects `soc2020_unit_groups.xlsx` in the repo root.
- `score.py` reads generated markdown from `pages/` and writes `scores.json` by default.
- If optional raw overlay files are missing, the pipeline still runs, but regenerated outputs will be leaner than the committed site payload.

## Core files

| File | Purpose |
|------|---------|
| `uk_job_data.py` | ONS workbook parser and UK occupation normalization |
| `make_csv.py` | Builds `occupations.csv` and `occupations.json` |
| `process.py` | Builds `pages/*.md` from SOC descriptions |
| `score.py` | Scores occupations for AI exposure |
| `build_site_data.py` | Builds `site/data.json` |
| `site/index.html` | Static frontend entry point |
| `site/ui.js` | Frontend state, search, tooltips, and detail panel |
| `site/treemap.js` | Treemap layout and drawing |
| `.env.example` | Optional environment variable template |
