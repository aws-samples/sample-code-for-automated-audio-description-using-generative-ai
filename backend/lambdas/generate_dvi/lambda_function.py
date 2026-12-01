"""Generate DVI narration text from visual segment analyses using Claude.

Model: Anthropic Claude Sonnet 5.5 via a Bedrock inference profile
(``us.anthropic.claude-sonnet-5-5`` by default).

Claude 5-family models differ from Sonnet 4.5 in two ways that matter here:

* **Adaptive thinking is on by default.** A request that omits ``thinking``
  spends output tokens on reasoning (billed as output tokens) and can exhaust a
  small ``max_tokens`` before any narration text is produced, leaving the text
  block empty. Sonnet 5.5 rejects ``{"type": "disabled"}``; the lowest setting
  is ``{"type": "between_tools"}`` combined with ``output_config.effort`` of
  ``low``/``medium``/``high``. See
  https://docs.aws.amazon.com/bedrock/latest/userguide/claude-messages-adaptive-thinking.html
* **``temperature`` is deprecated** and returns a ValidationException, so the
  request omits it unless ``CLAUDE_TEMPERATURE`` is set explicitly (for older
  model IDs).

Narration text is guaranteed non-empty: the handler reads every ``text`` block
(not only ``content[0]``), retries once with a larger ``max_tokens`` when the
model stops on ``max_tokens`` without text, and finally falls back to a trimmed
sentence of the visual analysis.

The narration language comes from the execution's ``language`` object (set by
ValidateInput; default en-US). The visual analyses from Pegasus stay in English;
Claude writes the narration directly in the target language, and the word
budget uses the language's ``words_per_second`` rate.
"""
import json
import os
import re

import boto3

s3 = boto3.client("s3")
CLAUDE_MODEL_ID = os.environ.get("CLAUDE_MODEL_ID", "us.anthropic.claude-sonnet-5-5")


def _setting(name, default):
    """Read an env setting; "none"/"off" (any case) means "omit this field"."""
    value = os.environ.get(name, default)
    return "" if value.strip().lower() in ("", "none", "off") else value.strip()


# Thinking configuration. "between_tools" turns off up-front thinking on Sonnet
# 5.5 (its lowest setting); "adaptive" lets the model decide; "none" sends no
# thinking field (use that for Sonnet 4.5 and earlier, which do not support
# adaptive thinking).
CLAUDE_THINKING_TYPE = _setting("CLAUDE_THINKING_TYPE", "between_tools")
# Effort for adaptive/between_tools thinking: low | medium | high. "none" omits it.
CLAUDE_EFFORT = _setting("CLAUDE_EFFORT", "low")
# Deprecated on Claude 5-family models. Leave empty unless using an older model.
CLAUDE_TEMPERATURE = os.environ.get("CLAUDE_TEMPERATURE", "")
# Hard cap on thinking + text. Narration is < 60 words, so 1024 is generous;
# the retry doubles it in case adaptive thinking is enabled.
CLAUDE_MAX_TOKENS = int(os.environ.get("CLAUDE_MAX_TOKENS", "1024"))
REGION = os.environ.get("AWS_REGION", "us-east-1")
bedrock = boto3.client("bedrock-runtime", region_name=REGION)

# Complementary audio-description guidance, paraphrased in our own words from
# widely used industry AD style guidance (broadcaster/streamer style guides; the
# same principles appear in ACB/ADP and Ofcom guidance). These REFINE the core
# rules in the prompt and are deliberately subordinate to them: the word budget
# and "cover the essential first" rule always win when space is tight. Nothing
# here should contradict the core rules (e.g., we describe a *visible* expression
# rather than naming an emotion, which keeps the "no interpretation" rule intact).
COMPLEMENTARY_GUIDANCE = """\
Additional guidance — apply only when it fits within the word limit and after the most essential information is covered:
- Accuracy over detail: if the visual analysis does not clearly establish something, use a general term rather than guess (e.g., "herbs," not a specific herb), and never invent details the analysis does not support.
- Describe people by observable attributes (approximate age, build, hair, clothing) when relevant; do not assume or state race, ethnicity, or gender the analysis has not established. Give comparable characters comparable detail, and use person-first wording (e.g., "a swimmer with one leg").
- Convey meaningful facial expressions and body language through what is visible (a furrowed brow, clenched fists) rather than by naming the emotion; omit them when they merely repeat what is already obvious.
- Prefer one precise, vivid verb over a weak verb plus an adverb (e.g., "hobbles" rather than "walks with difficulty").
- Use a pronoun only when its referent is unambiguous; otherwise name the subject briefly.
- Give direction relative to the viewer when it matters (e.g., "to the left of the doorway").
- Mention setting, time of day, or weather only when meaningful to the scene.
- Do not censor: describe sensitive content (violence, intimacy) plainly and factually, with word choice appropriate to the audience."""


DEFAULT_LANGUAGE = {
    "language_code": "en-US",
    "language_name": "English (United States)",
    "words_per_second": 2.5,
}

# Last-resort narration for non-English runs. The analysis-sentence fallback is
# English (Pegasus output), so other languages use a neutral phrase instead.
GENERIC_FALLBACK = {
    "en": "Scene continues.",
    "es": "La escena continúa.",
    "fr": "La scène continue.",
    "de": "Die Szene geht weiter.",
    "it": "La scena continua.",
    "pt": "A cena continua.",
}


def resolve_language(event):
    """Merge the execution's language object over the en-US default."""
    language = dict(DEFAULT_LANGUAGE)
    language.update({k: v for k, v in (event.get("language") or {}).items() if v})
    return language


def is_english(language):
    return language["language_code"].lower().startswith("en")


def language_instruction(language):
    """Prompt lines that set the output language (empty for English)."""
    if is_english(language):
        return ""
    return (
        f"- Write the narration in {language['language_name']} "
        f"(language code {language['language_code']}), using natural, idiomatic wording for that "
        "audience. The visual analysis and the examples in these instructions are in English; "
        "do not translate word for word and do not include any English.\n"
    )


def build_request_body(prompt, max_tokens):
    """Build the Messages API body for the configured Claude model."""
    body = {
        "anthropic_version": "bedrock-2023-05-31",
        "max_tokens": max_tokens,
        "messages": [{"role": "user", "content": prompt}],
    }
    if CLAUDE_THINKING_TYPE:
        body["thinking"] = {"type": CLAUDE_THINKING_TYPE}
    if CLAUDE_EFFORT:
        # effort lives in output_config, not inside thinking (400 otherwise).
        body["output_config"] = {"effort": CLAUDE_EFFORT}
    if CLAUDE_TEMPERATURE:
        body["temperature"] = float(CLAUDE_TEMPERATURE)
    return body


def extract_text(result):
    """Join all text blocks of a Messages API response (skips thinking blocks)."""
    parts = [
        block.get("text", "")
        for block in result.get("content", [])
        if block.get("type") == "text"
    ]
    return "".join(parts).strip()


def clean_narration(text):
    """Strip a leading 'Narration:' label and wrapping quotes the model may add."""
    text = re.sub(r"^\s*narration\s*:\s*", "", text, flags=re.IGNORECASE).strip()
    if len(text) >= 2 and text[0] in "\"'“" and text[-1] in "\"'”":
        text = text[1:-1].strip()
    return text


def hard_trim(text, max_words):
    """Cut text to max_words, preferring to end at a sentence boundary."""
    words = text.split()
    if len(words) <= max_words:
        return text
    kept = " ".join(words[:max_words])
    # Prefer ending at a sentence boundary inside the kept part; a complete
    # shorter sentence reads better than one cut mid-clause.
    last_end = max(kept.rfind(". "), kept.rfind("! "), kept.rfind("? "))
    if last_end > 0:
        return kept[: last_end + 1]
    # Otherwise end at a clause boundary in the second half, if there is one.
    last_comma = max(kept.rfind(", "), kept.rfind("; "))
    if last_comma > len(kept) // 2:
        return kept[:last_comma] + "."
    return kept.rstrip(",;:") + "."


def fallback_narration(analysis_text, max_words, language=None):
    """Last-resort narration built from the analysis so the segment is never silent."""
    if language and not is_english(language):
        return GENERIC_FALLBACK.get(language["language_code"][:2].lower(), GENERIC_FALLBACK["en"])
    sentence = re.split(r"(?<=[.!?])\s+", analysis_text.strip())[0] if analysis_text else ""
    words = sentence.split()
    if not words:
        return "Scene continues."
    if len(words) > max_words:
        sentence = " ".join(words[:max_words]).rstrip(",;:") + "."
    return sentence


def invoke_claude(prompt, max_tokens):
    """Invoke the model once; return (text, usage, stop_reason)."""
    response = bedrock.invoke_model(
        modelId=CLAUDE_MODEL_ID,
        contentType="application/json",
        accept="application/json",
        body=json.dumps(build_request_body(prompt, max_tokens)),
    )
    result = json.loads(response["body"].read().decode())
    return extract_text(result), result.get("usage", {}), result.get("stop_reason")


def shorten_prompt(narration, max_words, language=None):
    """Ask the model to cut an over-budget narration down to the word limit."""
    language_line = ""
    if language and not is_english(language):
        language_line = f" Keep it in {language['language_name']}."
    return f"""The following audio description narration is {len(narration.split())} words, but it must fit a pause in dialogue and the hard limit is {max_words} words.

Narration:
{narration}

Rewrite it in at most {max_words} words. Keep the information most essential for comprehension, drop secondary detail first, keep present tense and third person, and do not add anything new.{language_line} Reply with the narration text only."""


def previous_narration_block(previous):
    """Continuity context so consecutive narrations do not restate the setting."""
    if not previous:
        return ""
    return f"""
Narration already spoken for the previous gap (at {previous['start']:.1f} seconds):
"{previous['dvi_text']}"
Do not repeat setting or character details it already established unless the scene has changed; continue from it.
"""


def lambda_handler(event, context):
    video_id = event["video_id"]
    bucket = event["bucket"]
    language = resolve_language(event)
    words_per_second = float(language["words_per_second"])

    # Get silences
    silence_key = f"transcribe/{video_id}/silences.json"
    silence_obj = s3.get_object(Bucket=bucket, Key=silence_key)
    silences = json.loads(silence_obj["Body"].read())["silences"]

    # Get segment analyses
    analyses_key = f"analyses/{video_id}/segment-analyses.json"
    analyses_obj = s3.get_object(Bucket=bucket, Key=analyses_key)
    segment_analyses = json.loads(analyses_obj["Body"].read())["segment_analyses"]

    dvi_segments = []
    bedrock_input_tokens = 0
    bedrock_output_tokens = 0
    bedrock_thinking_tokens = 0
    fallback_count = 0
    shortened_count = 0
    previous = None

    for silence in silences:
        analysis = next(
            (
                a
                for a in segment_analyses
                if abs(a["start_time"] - silence["start"]) < 0.01
            ),
            None,
        )

        if not analysis:
            continue

        max_words = max(3, int(silence["duration"] * words_per_second))
        prompt = f"""You are writing audio description (AD) narration for a video, following international accessibility standards (FCC, CRTC/Canadian Audio Description Guidelines, WCAG 2.1 SC 1.2.5).

Visual analysis of this segment:
{analysis['analysis']}

Timestamp: {silence['start']:.1f} seconds
Available silence duration: {silence['duration']:.1f} seconds
{previous_narration_block(previous)}
Write the audio description narration following these rules:
- Length is the first constraint: at most {max_words} words, ideally about {max(3, int(max_words * 0.7))}. Count your words. If you cannot fit everything, keep only what is essential for comprehension.
- Describe only what is seen — never interpret motivations, emotions, or meaning
- Use present tense, third person
- Be objective, simple, and succinct
- Prioritize information essential for comprehension
- Match the tone and style of the content
- Write a single flowing sentence or two short sentences — no bullet points
- Do not start with "We see" or "The screen shows"
- Reply with the narration text only, no preamble, labels, or quotation marks
{language_instruction(language)}
{COMPLEMENTARY_GUIDANCE}

Narration:"""

        dvi_text = ""
        try:
            dvi_text, usage, stop_reason = invoke_claude(prompt, CLAUDE_MAX_TOKENS)
            bedrock_input_tokens += usage.get("input_tokens", 0)
            bedrock_output_tokens += usage.get("output_tokens", 0)
            bedrock_thinking_tokens += (
                usage.get("output_tokens_details", {}).get("thinking_tokens", 0)
            )
            if not dvi_text:
                # Thinking (if enabled) or a max_tokens stop consumed the budget
                # before any text was emitted. Retry once with more headroom.
                print(
                    f"Empty narration at {silence['start']:.1f}s "
                    f"(stop_reason={stop_reason}); retrying with larger max_tokens"
                )
                dvi_text, usage, stop_reason = invoke_claude(prompt, CLAUDE_MAX_TOKENS * 4)
                bedrock_input_tokens += usage.get("input_tokens", 0)
                bedrock_output_tokens += usage.get("output_tokens", 0)
                bedrock_thinking_tokens += (
                    usage.get("output_tokens_details", {}).get("thinking_tokens", 0)
                )
            dvi_text = clean_narration(dvi_text)

            if len(dvi_text.split()) > max_words:
                # Over budget: one rewrite pass, then a hard trim as last resort,
                # so the spoken clip fits the gap (checked PASS/FAIL downstream).
                print(
                    f"Narration at {silence['start']:.1f}s is {len(dvi_text.split())} words "
                    f"(limit {max_words}); asking for a shorter version"
                )
                shorter, usage, _ = invoke_claude(shorten_prompt(dvi_text, max_words, language), CLAUDE_MAX_TOKENS)
                bedrock_input_tokens += usage.get("input_tokens", 0)
                bedrock_output_tokens += usage.get("output_tokens", 0)
                bedrock_thinking_tokens += (
                    usage.get("output_tokens_details", {}).get("thinking_tokens", 0)
                )
                shorter = clean_narration(shorter)
                if shorter:
                    dvi_text = shorter
                if len(dvi_text.split()) > max_words:
                    dvi_text = hard_trim(dvi_text, max_words)
                shortened_count += 1
        except Exception as e:
            print(f"Claude error at {silence['start']:.1f}s: {e}")
            dvi_text = ""

        if not dvi_text:
            # Never leave a gap silent or emit an error string to Polly.
            dvi_text = fallback_narration(analysis.get("analysis", ""), max_words, language)
            fallback_count += 1
            print(f"Using fallback narration at {silence['start']:.1f}s: {dvi_text}")

        segment = {
            "start": silence["start"],
            "end": silence["end"],
            "duration": silence["duration"],
            "dvi_text": dvi_text,
        }
        dvi_segments.append(segment)
        previous = segment

    output_key = f"dvi/{video_id}/dvi-segments.json"
    s3.put_object(
        Bucket=bucket,
        Key=output_key,
        Body=json.dumps(
            {
                "model_id": CLAUDE_MODEL_ID,
                "language_code": language["language_code"],
                "segments": dvi_segments,
            }, indent=2
        ),
    )

    return {
        "statusCode": 200,
        "video_id": video_id,
        "bucket": bucket,
        "dvi_segments": len(dvi_segments),
        "cost_metadata": {
            "model_id": CLAUDE_MODEL_ID,
            "language_code": language["language_code"],
            "bedrock_input_tokens": bedrock_input_tokens,
            "bedrock_output_tokens": bedrock_output_tokens,
            "bedrock_thinking_tokens": bedrock_thinking_tokens,
            "fallback_narrations": fallback_count,
            "shortened_narrations": shortened_count,
        },
    }
