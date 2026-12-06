"""Scores new postings against profile.md with Claude (structured JSON output)."""
import json
import os

import anthropic

MODEL = os.environ.get("CLAUDE_MODEL", "claude-opus-5-5")
BATCH = 25

SCHEMA = {
    "type": "object",
    "properties": {
        "results": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string"},
                    "score": {"type": "integer"},
                    "track": {"type": "string", "enum": ["ph", "ub", "none"]},
                    "german": {"type": "string", "enum": ["hoch", "mittel", "ok"]},
                    "reason": {"type": "string"},
                },
                "required": ["id", "score", "track", "german", "reason"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["results"],
    "additionalProperties": False,
}

INSTRUCTIONS = """You rank job postings for one job seeker. The profile is below.

For each posting return:
- score 0-100: how worthwhile it is for her to apply. 85+ = near-perfect fit, 70-84 = strong, 50-69 = possible stretch,
  below 40 = not a fit. Penalise distance from Frankfurt/Rhine-Main moderately (far away but excellent can still be 65-75),
  penalise roles that clearly need qualifications she lacks, very senior roles, and internships.
- track: "ph" (public health / primary goal), "ub" (transitional role outside public health) or "none".
- german: how much German the job likely needs: "hoch" (fluent/C1+, German-speaking public administration),
  "mittel" (good German probably expected), "ok" (her C1 German or English is enough).
- reason: 1-2 plain English sentences on why it fits or not, naming the concrete link to her experience and the main risk.

You only see title, employer, location and source, plus page text for some. Judge from that; say so if unsure.
Postings for watched pages contain the page's text: judge whether it currently advertises something relevant to her.

PROFILE:
"""


def _client():
    return anthropic.Anthropic()  # reads ANTHROPIC_API_KEY


def score(items, profile_text):
    """items: list of dicts with 'key' plus job fields. Returns {key: result}."""
    if not os.environ.get("ANTHROPIC_API_KEY"):
        print("ANTHROPIC_API_KEY not set: skipping scoring")
        return {}
    client = _client()
    results = {}
    for i in range(0, len(items), BATCH):
        chunk = items[i:i + BATCH]
        listing = [{
            "id": it["key"], "title": it["title"], "employer": it["employer"],
            "location": it.get("location", ""), "source": it["source"],
            "found_by_search_for": "public health" if it.get("hint") == "ph" else "transitional roles",
            **({"page_text": it["page_text"][:2500]} if it.get("page_text") else {}),
        } for it in chunk]
        try:
            resp = client.beta.messages.create(
                model=MODEL,
                max_tokens=16000,
                betas=["server-side-fallback-2026-07-01"],
                fallbacks="default",
                output_config={"effort": "low", "format": {"type": "json_schema", "schema": SCHEMA}},
                system=INSTRUCTIONS + profile_text,
                messages=[{"role": "user", "content": "Score these postings:\n" + json.dumps(listing, ensure_ascii=False)}],
            )
        except anthropic.RateLimitError as e:
            print("rate limited, skipping rest of scoring this run:", e)
            break
        except anthropic.APIStatusError as e:
            print("API error while scoring:", e.status_code, e)
            continue
        except anthropic.APIConnectionError as e:
            print("connection error while scoring:", e)
            continue
        if resp.stop_reason == "refusal":
            print("scoring request was declined; leaving these unscored")
            continue
        text = next((b.text for b in resp.content if b.type == "text"), "")
        try:
            for r in json.loads(text)["results"]:
                results[r["id"]] = r
        except (json.JSONDecodeError, KeyError) as e:
            print("could not parse scoring output:", e)
    return results
