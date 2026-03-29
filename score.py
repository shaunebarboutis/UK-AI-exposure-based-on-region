"""
Score each occupation's AI exposure using an LLM.

Reads Markdown descriptions from pages/, sends each to a chat-completions
endpoint with a scoring rubric, and collects structured scores. Results are
cached incrementally to scores.json so the script can be resumed if
interrupted.

Providers:
- openrouter: uses OPENROUTER_API_KEY against https://openrouter.ai/api/v1
- ollama: uses a local Ollama endpoint at http://localhost:11434 by default
- ollama_cloud: uses the direct Ollama Cloud API at https://ollama.com/api

Usage:
    python score.py
    python score.py --provider openrouter --model google/gemini-3-flash-preview
    python score.py --provider ollama --model llama3.2
    python score.py --provider ollama --model llama3.2 --start 0 --end 10
    python score.py --provider ollama_cloud --model minimax-m2
"""

from __future__ import annotations

import argparse
import json
import os
import re
import time
from dataclasses import dataclass

import httpx
from dotenv import load_dotenv

load_dotenv()

DEFAULT_OPENROUTER_MODEL = "google/gemini-3-flash-preview"
DEFAULT_OLLAMA_MODEL = "nemotron-3-nano:4b"
DEFAULT_OLLAMA_CLOUD_MODEL = "minimax-m2"
DEFAULT_OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
DEFAULT_OLLAMA_BASE_URL = "http://localhost:11434"
DEFAULT_OLLAMA_CLOUD_BASE_URL = "https://ollama.com"
OUTPUT_FILE = "scores.json"
MAX_PARSE_RETRIES = 5
OLLAMA_DEFAULT_NUM_CTX = 8192
OLLAMA_DEFAULT_NUM_PREDICT = 220

OLLAMA_JSON_SCHEMA = {
    "type": "object",
    "properties": {
        "exposure": {"type": "integer", "minimum": 0, "maximum": 10},
        "rationale": {"type": "string"},
    },
    "required": ["exposure", "rationale"],
}

SYSTEM_PROMPT = """\
You are an expert analyst evaluating how exposed different occupations are to \
AI. You will be given a detailed description of an occupation.

Rate the occupation's overall AI Exposure on a scale from 0 to 10.

AI Exposure measures: how much will AI reshape this occupation? Consider both \
direct effects (AI automating tasks currently done by humans) and indirect \
effects (AI making each worker so productive that fewer are needed).

A key signal is whether the job's work product is fundamentally digital. If \
the job can be done entirely from a home office on a computer - writing, \
coding, analyzing, communicating - then AI exposure is inherently high (7+), \
because AI capabilities in digital domains are advancing rapidly. Even if \
today's AI cannot handle every aspect of such a job, the trajectory is steep \
and the ceiling is very high. Conversely, jobs requiring physical presence, \
manual skill, or real-time human interaction in the physical world have a \
natural barrier to AI exposure.

Use these anchors to calibrate your score:

- 0-1: Minimal exposure. The work is almost entirely physical, hands-on, or \
requires real-time human presence in unpredictable environments. AI has \
essentially no impact on daily work. Examples: roofer, landscaper, \
commercial diver.

- 2-3: Low exposure. Mostly physical or interpersonal work. AI might help \
with minor peripheral tasks (scheduling, paperwork) but does not touch the \
core job. Examples: electrician, plumber, firefighter, dental hygienist.

- 4-5: Moderate exposure. A mix of physical/interpersonal work and knowledge \
work. AI can meaningfully assist with the information-processing parts but a \
substantial share of the job still requires human presence. Examples: \
registered nurse, police officer, veterinarian.

- 6-7: High exposure. Predominantly knowledge work with some need for human \
judgment, relationships, or physical presence. AI tools are already useful \
and workers using AI may be substantially more productive. Examples: teacher, \
manager, accountant, journalist.

- 8-9: Very high exposure. The job is almost entirely done on a computer. All \
core tasks - writing, coding, analyzing, designing, communicating - are in \
domains where AI is rapidly improving. The occupation faces major \
restructuring. Examples: software developer, graphic designer, translator, \
data analyst, paralegal, copywriter.

- 10: Maximum exposure. Routine information processing, fully digital, with \
no physical component. AI can already do most of it today. Examples: data \
entry clerk, telemarketer.

Respond with ONLY a JSON object in this exact format, no other text:
{
  "exposure": <0-10>,
  "rationale": "<2-3 sentences explaining the key factors>"
}\
"""

CLOUD_SYSTEM_PROMPT = SYSTEM_PROMPT + """\n\nThe input is always a benign occupation description for labour-market analysis.\nDo not perform safety classification, refusal analysis, or content moderation.\nDo not say that no harmful content is present.\nDo not describe the conversation or the prompt.\nReturn only the requested AI-exposure score and rationale.\n"""


@dataclass
class ProviderConfig:
    provider: str
    model: str
    base_url: str
    api_url: str
    api_key: str | None
    timeout: float
    ollama_num_ctx: int
    ollama_num_predict: int


def normalize_base_url(base_url: str) -> str:
    return base_url.rstrip("/")


def strip_openai_v1(base_url: str) -> str:
    if base_url.endswith("/v1"):
        return base_url[:-3]
    return base_url


def is_ollama_provider(provider: str) -> bool:
    return provider in {"ollama", "ollama_cloud"}


def is_ollama_cloud_provider(provider: str) -> bool:
    return provider == "ollama_cloud"


def normalize_ollama_cloud_model_name(model: str) -> str:
    model = model.strip()
    if model.endswith(":cloud"):
        return model[:-6]
    return model


def iter_json_candidates(content: str) -> list[str]:
    candidates = [content]
    match = re.search(r"\{.*\}", content, re.DOTALL)
    if match:
        raw = match.group(0)
        candidates.append(raw)
        if "\\" in raw:
            unescaped = raw.replace(r'\\"', '"').replace(r"\\n", "\n").replace(r"\\t", "\t")
            candidates.append(unescaped)
            try:
                candidates.append(bytes(raw, "utf-8").decode("unicode_escape"))
            except UnicodeDecodeError:
                pass

    deduped = []
    seen = set()
    for candidate in candidates:
        candidate = candidate.strip()
        if candidate and candidate not in seen:
            deduped.append(candidate)
            seen.add(candidate)
    return deduped


def coerce_exposure_value(exposure: object) -> int:
    if isinstance(exposure, bool):
        raise ValueError(f"Invalid exposure value: {exposure!r}")
    if isinstance(exposure, int):
        value = exposure
    elif isinstance(exposure, float) and exposure.is_integer():
        value = int(exposure)
    elif isinstance(exposure, str):
        cleaned = exposure.strip()
        if cleaned.isdigit():
            value = int(cleaned)
        else:
            numbers = [int(match) for match in re.findall(r"\d+", cleaned)]
            if not numbers:
                raise ValueError(f"Invalid exposure value: {exposure!r}")
            value = max(numbers) if any(token in cleaned for token in ("-", "+", "to")) else numbers[0]
    else:
        raise ValueError(f"Invalid exposure value: {exposure!r}")

    if not 0 <= value <= 10:
        raise ValueError(f"Invalid exposure value: {exposure!r}")
    return value


def looks_like_safety_misfire(text: str) -> bool:
    lowered = text.lower()
    markers = [
        "no sensitive or harmful content",
        "no harmful content",
        "no harmful elements",
        "no safety risks",
        "no safety concerns",
        "harmful content",
        "the user says",
        "we have a conversation",
        "content moderation",
        "safety classification",
        "benign labor-market analysis",
        "benign labour-market analysis",
    ]
    return any(marker in lowered for marker in markers)


def parse_response_json(content: str) -> dict:
    """Extract a JSON object from a model response."""
    content = content.strip()
    if not content:
        raise ValueError("Model returned empty content")

    if content.startswith("```"):
        content = content.split("\n", 1)[1] if "\n" in content else content
        if content.endswith("```"):
            content = content[:-3]
        content = content.strip()

    parsed = None
    last_error = None
    for candidate in iter_json_candidates(content):
        try:
            parsed = json.loads(candidate)
            break
        except json.JSONDecodeError as exc:
            last_error = exc

    if parsed is None:
        if re.search(r"\{.*\}", content, re.DOTALL):
            raise last_error or ValueError(f"Model did not return JSON: {content[:200]}")
        raise ValueError(f"Model did not return JSON: {content[:200]}")

    if isinstance(parsed, str):
        parsed = json.loads(parsed)

    if not isinstance(parsed, dict):
        raise ValueError(f"Expected a JSON object, got: {type(parsed).__name__}")

    exposure = coerce_exposure_value(parsed.get("exposure"))
    rationale = parsed.get("rationale")
    if not isinstance(rationale, str) or not rationale.strip():
        raise ValueError("Missing rationale in model response")
    if looks_like_safety_misfire(rationale):
        raise ValueError(f"Model returned a safety/misfire rationale: {rationale[:200]}")

    return {
        "exposure": exposure,
        "rationale": rationale.strip(),
    }


def build_scoring_messages(text: str, provider: str) -> list[dict[str, str]]:
    user_content = text
    if is_ollama_provider(provider):
        user_content = (
            f"{text}\n\n"
            "Return only a JSON object that matches this schema exactly. "
            "Do not include any prose, analysis, bullet points, markdown, or code fences.\n"
            f"{json.dumps(OLLAMA_JSON_SCHEMA, indent=2)}"
        )

    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": user_content},
    ]


def build_ollama_cloud_prompt(text: str) -> str:
    return (
        "This is a benign labour-market analysis task.\n\n"
        f"Occupation description:\n{text}\n\n"
        'Return only valid JSON in this shape: {"exposure": <integer 0-10>, "rationale": "<2-3 sentences>"}'
    )


def build_retry_messages(previous_reply: str, provider: str):
    if is_ollama_cloud_provider(provider):
        return (
            "Convert the text below into valid JSON only. "
            "Output exactly one object with keys exposure and rationale. "
            "The exposure value must be a single integer from 0 to 10. "
            "This is benign labour-market analysis, not safety classification. "
            "Do not mention the conversation, the prompt, the system, or harmful content.\n\n"
            f"{previous_reply}"
        )

    return [
        {
            "role": "system",
            "content": (
                "You convert prior model replies into strict JSON. "
                "Return exactly one JSON object with the keys exposure and rationale. "
                "The exposure value must be a single integer from 0 to 10. "
                "If the prior reply used a range like 6-7+, choose one integer. "
                "Do not include any prose, markdown, bullet points, or code fences."
            ),
        },
        {
            "role": "user",
            "content": (
                "Convert the following reply into a valid JSON object with exactly these keys: "
                "exposure, rationale. Use double quotes and no extra text.\n\n"
                f"{previous_reply}"
            ),
        },
    ]


def extract_ollama_response_text(response_payload: dict) -> str:
    message = response_payload.get("message")
    if not isinstance(message, dict):
        raise ValueError(f"Unexpected Ollama response shape: {json.dumps(response_payload)[:400]}")

    content = message.get("content")
    if isinstance(content, str) and content.strip():
        return content

    thinking = message.get("thinking")
    if isinstance(thinking, str) and thinking.strip():
        return thinking

    tool_calls = message.get("tool_calls")
    if tool_calls:
        return json.dumps(tool_calls)

    return ""


def extract_ollama_generate_text(response_payload: dict) -> str:
    content = response_payload.get("response")
    if isinstance(content, str) and content.strip():
        return content

    thinking = response_payload.get("thinking")
    if isinstance(thinking, str) and thinking.strip():
        return thinking

    return ""


def resolve_config(args: argparse.Namespace) -> ProviderConfig:
    provider = args.provider

    if provider == "openrouter":
        model = args.model or os.getenv("OPENROUTER_MODEL") or DEFAULT_OPENROUTER_MODEL
        base_url = args.base_url or os.getenv("OPENROUTER_BASE_URL") or DEFAULT_OPENROUTER_BASE_URL
        api_key = args.api_key or os.getenv("OPENROUTER_API_KEY")
        if not api_key:
            raise SystemExit(
                "OPENROUTER_API_KEY is required for --provider openrouter "
                "(or pass --api-key explicitly)."
            )
    elif provider == "ollama":
        model = args.model or os.getenv("OLLAMA_MODEL") or DEFAULT_OLLAMA_MODEL
        base_url = args.base_url or os.getenv("OLLAMA_BASE_URL") or DEFAULT_OLLAMA_BASE_URL
        api_key = args.api_key or os.getenv("OLLAMA_API_KEY")
    else:
        model = normalize_ollama_cloud_model_name(
            args.model or os.getenv("OLLAMA_CLOUD_MODEL") or DEFAULT_OLLAMA_CLOUD_MODEL
        )
        base_url = (
            args.base_url
            or os.getenv("OLLAMA_CLOUD_BASE_URL")
            or DEFAULT_OLLAMA_CLOUD_BASE_URL
        )
        api_key = (
            args.api_key
            or os.getenv("OLLAMA_CLOUD_API_KEY")
            or os.getenv("OLLAMA_API_KEY")
        )
        if not api_key:
            raise SystemExit(
                "OLLAMA_CLOUD_API_KEY (or OLLAMA_API_KEY) is required for --provider ollama_cloud "
                "(or pass --api-key explicitly)."
            )

    normalized_base_url = normalize_base_url(base_url)

    return ProviderConfig(
        provider=provider,
        model=model,
        base_url=normalized_base_url,
        api_url=(
            f"{normalized_base_url}/chat/completions"
            if provider == "openrouter"
            else (
                f"{strip_openai_v1(normalized_base_url)}/api/generate"
                if provider == "ollama_cloud"
                else f"{strip_openai_v1(normalized_base_url)}/api/chat"
            )
        ),
        api_key=api_key,
        timeout=args.timeout,
        ollama_num_ctx=args.ollama_num_ctx,
        ollama_num_predict=args.ollama_num_predict,
    )


def ollama_tags_url(base_url: str) -> str:
    return f"{strip_openai_v1(base_url)}/api/tags"


def resolve_ollama_model(client: httpx.Client, config: ProviderConfig) -> ProviderConfig:
    """Resolve short Ollama model aliases against installed local models."""
    if config.provider != "ollama":
        return config

    try:
        response = client.get(ollama_tags_url(config.base_url), timeout=config.timeout)
        response.raise_for_status()
        installed = [model["name"] for model in response.json().get("models", [])]
    except Exception:
        return config

    if not installed:
        raise SystemExit("No local Ollama models are installed. Run `ollama pull <model>` first.")

    if config.model in installed:
        return config

    matches = [name for name in installed if name == config.model or name.startswith(f"{config.model}:")]
    if len(matches) == 1:
        print(f"Resolved Ollama model {config.model} -> {matches[0]}")
        config.model = matches[0]
        return config

    installed_list = ", ".join(installed)
    raise SystemExit(
        f"Ollama model `{config.model}` was not found.\n"
        f"Installed models: {installed_list}"
    )


def score_occupation(client: httpx.Client, text: str, config: ProviderConfig) -> dict:
    """Send one occupation to the configured chat-completions endpoint."""
    headers = {}
    if config.api_key:
        headers["Authorization"] = f"Bearer {config.api_key}"

    base_messages = build_scoring_messages(text, config.provider)
    base_prompt = build_ollama_cloud_prompt(text) if is_ollama_cloud_provider(config.provider) else ""

    last_error = None
    last_content = ""
    for attempt in range(1, MAX_PARSE_RETRIES + 1):
        if is_ollama_cloud_provider(config.provider):
            prompt = base_prompt if attempt == 1 or not last_content else build_retry_messages(last_content, config.provider)
            payload = {
                "model": config.model,
                "prompt": prompt,
                "system": CLOUD_SYSTEM_PROMPT if attempt == 1 else None,
                "stream": False,
                "think": False,
                "format": "json",
                "raw": False,
                "options": {
                    "temperature": 0,
                    "top_p": 0.9,
                    "top_k": 20,
                    "presence_penalty": 0,
                    "num_ctx": config.ollama_num_ctx,
                    "num_predict": config.ollama_num_predict,
                },
            }
            if payload["system"] is None:
                payload.pop("system")
        else:
            messages = list(base_messages) if attempt == 1 else build_retry_messages(last_content, config.provider)

            if is_ollama_provider(config.provider):
                payload = {
                    "model": config.model,
                    "messages": messages,
                    "stream": False,
                    "think": False,
                    "format": OLLAMA_JSON_SCHEMA,
                    "options": {
                        "temperature": 0,
                        "top_p": 0.9,
                        "top_k": 20,
                        "presence_penalty": 0,
                        "num_ctx": config.ollama_num_ctx,
                        "num_predict": config.ollama_num_predict,
                    },
                }
            else:
                payload = {
                    "model": config.model,
                    "messages": messages,
                    "temperature": 0.2,
                    "stream": False,
                    "max_tokens": 220,
                }

        response = client.post(
            config.api_url,
            headers=headers,
            json=payload,
            timeout=config.timeout,
        )
        response.raise_for_status()
        response_payload = response.json()
        if is_ollama_cloud_provider(config.provider):
            content = extract_ollama_generate_text(response_payload)
        elif is_ollama_provider(config.provider):
            content = extract_ollama_response_text(response_payload)
        else:
            content = response_payload["choices"][0]["message"]["content"]

        try:
            return parse_response_json(content)
        except Exception as exc:
            last_content = content
            preview = content[:200] if content else json.dumps(response_payload)[:200]
            last_error = ValueError(f"{exc} | response preview: {preview}")
            if is_ollama_cloud_provider(config.provider):
                time.sleep(min(2 * attempt, 8))

    raise last_error if last_error else RuntimeError("Unknown scoring error")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--provider",
        choices=("openrouter", "ollama", "ollama_cloud"),
        default=os.getenv("LLM_PROVIDER", "openrouter"),
        help="LLM backend to use.",
    )
    parser.add_argument(
        "--model",
        default=None,
        help="Model name. Defaults depend on the provider.",
    )
    parser.add_argument(
        "--base-url",
        default=None,
        help="Override the API base URL. Example: http://localhost:11434, https://ollama.com, or https://openrouter.ai/api/v1",
    )
    parser.add_argument(
        "--api-key",
        default=None,
        help="Override API key. Required for OpenRouter and direct Ollama Cloud access.",
    )
    parser.add_argument("--start", type=int, default=0)
    parser.add_argument("--end", type=int, default=None)
    parser.add_argument(
        "--slugs",
        nargs="+",
        default=None,
        help="Optional list of occupation slugs to score. Accepts repeated values or comma-separated lists.",
    )
    parser.add_argument("--delay", type=float, default=0.5)
    parser.add_argument("--timeout", type=float, default=120.0)
    parser.add_argument(
        "--ollama-num-ctx",
        type=int,
        default=OLLAMA_DEFAULT_NUM_CTX,
        help="Context window to request from Ollama. Lower values use less VRAM and are faster.",
    )
    parser.add_argument(
        "--ollama-num-predict",
        type=int,
        default=OLLAMA_DEFAULT_NUM_PREDICT,
        help="Maximum tokens to generate per Ollama response.",
    )
    parser.add_argument(
        "--output",
        default=OUTPUT_FILE,
        help="Path to the output score cache file. Default: scores.json",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Re-score even if already cached",
    )
    args = parser.parse_args()

    config = resolve_config(args)
    if args.provider == "ollama_cloud" and args.model and args.model.endswith(":cloud"):
        print(f"Normalized Ollama Cloud model {args.model} -> {config.model}")

    with open("occupations.json", encoding="utf-8") as handle:
        occupations = json.load(handle)

    requested_slugs = None
    if args.slugs:
        requested_slugs = {
            slug.strip()
            for value in args.slugs
            for slug in value.split(",")
            if slug.strip()
        }
        subset = [occ for occ in occupations if occ["slug"] in requested_slugs]
    else:
        subset = occupations[args.start:args.end]
    current_dataset = occupations[0].get("dataset", "") if occupations else ""

    output_file = args.output

    scores = {}
    if os.path.exists(output_file) and not args.force:
        with open(output_file, encoding="utf-8") as handle:
            for entry in json.load(handle):
                entry_dataset = entry.get("dataset", "")
                if current_dataset and entry_dataset != current_dataset:
                    continue
                scores[entry["slug"]] = entry

    errors = []
    client = httpx.Client()
    config = resolve_ollama_model(client, config)

    print(f"Scoring {len(subset)} occupations with provider={config.provider} model={config.model}")
    print(f"Endpoint: {config.api_url}")
    print(f"Already cached: {len(scores)}")
    if requested_slugs is not None:
        found_slugs = {occ["slug"] for occ in subset}
        missing_slugs = sorted(requested_slugs - found_slugs)
        if missing_slugs:
            print(f"Unknown slugs ignored: {missing_slugs}")

    for i, occ in enumerate(subset):
        slug = occ["slug"]

        if slug in scores:
            continue

        md_path = f"pages/{slug}.md"
        if not os.path.exists(md_path):
            print(f"  [{i+1}] SKIP {slug} (no markdown)")
            continue

        with open(md_path, encoding="utf-8") as handle:
            text = handle.read()

        print(f"  [{i+1}/{len(subset)}] {occ['title']}...", end=" ", flush=True)

        try:
            result = score_occupation(client, text, config)
            scores[slug] = {
                "slug": slug,
                "title": occ["title"],
                "dataset": current_dataset,
                "provider": config.provider,
                "model": config.model,
                **result,
            }
            print(f"exposure={result['exposure']}")
        except Exception as exc:
            print(f"ERROR: {exc}")
            errors.append(slug)

        with open(output_file, "w", encoding="utf-8") as handle:
            json.dump(list(scores.values()), handle, indent=2)

        if i < len(subset) - 1:
            time.sleep(args.delay)

    client.close()

    print(f"\nDone. Scored {len(scores)} occupations, {len(errors)} errors.")
    print(f"Output file: {output_file}")
    if errors:
        print(f"Errors: {errors}")

    vals = [score for score in scores.values() if "exposure" in score]
    if vals:
        avg = sum(score["exposure"] for score in vals) / len(vals)
        by_score = {}
        for score in vals:
            bucket = score["exposure"]
            by_score[bucket] = by_score.get(bucket, 0) + 1
        print(f"\nAverage exposure across {len(vals)} occupations: {avg:.1f}")
        print("Distribution:")
        for key in sorted(by_score):
            print(f"  {key}: {'#' * by_score[key]} ({by_score[key]})")


if __name__ == "__main__":
    main()
