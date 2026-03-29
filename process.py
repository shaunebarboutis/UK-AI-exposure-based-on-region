"""
Generate pages/<slug>.md for the UK occupation dataset.

Usage:
    python process.py
    python process.py --force
    python process.py --description-workbook soc2020_unit_groups.xlsx
"""

from __future__ import annotations

import argparse
import json
import os

from uk_job_data import (
    DEFAULT_DESCRIPTION_WORKBOOK,
    SOC2020_DESCRIPTION_DOWNLOAD_URL,
    load_uk_descriptions,
    render_uk_markdown,
)

DATASET_ID = "uk-ons-aps"


def load_occupations(path: str = "occupations.json") -> list[dict]:
    if not os.path.exists(path):
        raise SystemExit(
            f"Missing occupations file: {path}\n"
            "Run `python make_csv.py` first to build occupations.json."
        )

    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def validate_dataset(occupations: list[dict]) -> None:
    if not occupations:
        raise SystemExit("occupations.json is empty.")

    dataset = occupations[0].get("dataset", "")
    if dataset and dataset != DATASET_ID:
        raise SystemExit(
            f"Unsupported dataset `{dataset}`.\n"
            "This repository is configured for the UK ONS dataset only."
        )


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate Markdown occupation pages")
    parser.add_argument("--force", action="store_true", help="Re-process even if .md exists")
    parser.add_argument(
        "--description-workbook",
        default=DEFAULT_DESCRIPTION_WORKBOOK,
        help="Path to the ONS SOC 2020 description workbook.",
    )
    args = parser.parse_args()

    occupations = load_occupations()
    validate_dataset(occupations)

    if not os.path.exists(args.description_workbook):
        raise SystemExit(
            f"Missing UK description workbook: {args.description_workbook}\n"
            f"Download the official ONS file from:\n{SOC2020_DESCRIPTION_DOWNLOAD_URL}"
        )

    descriptions = load_uk_descriptions(args.description_workbook)
    os.makedirs("pages", exist_ok=True)

    processed = 0
    skipped = 0
    missing_descriptions = 0

    for occupation in occupations:
        slug = occupation["slug"]
        md_path = f"pages/{slug}.md"

        if not args.force and os.path.exists(md_path):
            skipped += 1
            continue

        description = descriptions.get(occupation.get("soc_code", ""))
        if description is None:
            missing_descriptions += 1

        markdown = render_uk_markdown(occupation, description)
        with open(md_path, "w", encoding="utf-8") as handle:
            handle.write(markdown)
        processed += 1

    total_md = len([name for name in os.listdir("pages") if name.endswith(".md")])
    print(f"Dataset: {DATASET_ID}")
    print(
        f"Processed: {processed}, Skipped (cached): {skipped}, "
        f"Missing descriptions: {missing_descriptions}"
    )
    print(f"Total Markdown files: {total_md}")


if __name__ == "__main__":
    main()
