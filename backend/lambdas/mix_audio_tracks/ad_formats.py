"""Audio description (AD) script serialisers: WebVTT and TTML2 DAPT.

Both formats are built from the same list of AD events, one per narration
clip: ``{"id", "begin", "end", "text"}`` with times in seconds on the
programme timeline.

WebVTT
    W3C WebVTT (https://www.w3.org/TR/webvtt1/). The file is meant for an HTML
    ``<track kind="descriptions">`` element, which is why the header line
    carries no extra metadata and the synthetic-voice note is a ``NOTE`` block.

DAPT
    W3C "Dubbing and Audio description Profiles of TTML2" (DAPT),
    https://www.w3.org/TR/dapt/ (Candidate Recommendation Draft at the time of
    writing). The document is an *As-recorded Script*
    (``daptm:scriptType="asRecorded"``, DAPT 4.1.3): it describes audio that
    has already been produced. Each Script Event (DAPT 4.3) is a ``<div>`` with
    an ``xml:id``, ``begin``/``end`` and ``daptm:represents="visual.nonText"``,
    holding one Text object (``<p>``) with an Audio Recording (DAPT 4.9.1) that
    points into the programme-length AD stem with ``clipBegin``/``clipEnd``, as
    in DAPT Example 6. All time expressions use clock time (DAPT 5.7.5) on the
    media time base (DAPT 5.7.1).

``validate_dapt`` checks the document against the DAPT constraints this
serialiser relies on; it is a structural check, not a full DAPT validator.
"""
import re
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape, quoteattr

TT_NS = "http://www.w3.org/ns/ttml"
TTP_NS = "http://www.w3.org/ns/ttml#parameter"
DAPTM_NS = "http://www.w3.org/ns/ttml/profile/dapt#metadata"
XML_NS = "http://www.w3.org/XML/1998/namespace"
DAPT_CONTENT_PROFILE = "http://www.w3.org/ns/ttml/profile/dapt1.0/content"

# DAPT 4.1.3 Script Type values.
SCRIPT_TYPES = {"originalTranscript", "translatedTranscript", "preRecording", "asRecorded"}
# DAPT H.2.2 <content-descriptor> registry (Provisional entries).
CONTENT_DESCRIPTORS = {
    "audio", "audio.dialogue", "audio.nonDialogueSounds",
    "visual", "visual.dialogue", "visual.nonText", "visual.text",
    "visual.text.title", "visual.text.credit", "visual.text.location",
}

CLOCK_TIME = re.compile(r"^(\d{2,}):([0-5]\d):([0-5]\d(?:\.\d+)?)$")
VTT_TIME = re.compile(r"^(\d{2,}):([0-5]\d):([0-5]\d)\.(\d{3})$")


def clock_time(seconds):
    """Seconds to hh:mm:ss.sss (DAPT clock time and WebVTT timestamp)."""
    millis = int(round(max(0.0, seconds) * 1000))
    hours, rem = divmod(millis, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    secs, ms = divmod(rem, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}.{ms:03d}"


def parse_clock_time(value):
    match = CLOCK_TIME.match(value or "")
    if not match:
        return None
    return int(match.group(1)) * 3600 + int(match.group(2)) * 60 + float(match.group(3))


def build_events(audio_files, programme_duration=None):
    """AD events from synthesis metadata.

    The event ends when the spoken clip ends (falling back to the end of the
    silence gap when the clip length is unknown) and never runs past the end of
    the programme.
    """
    events = []
    for audio in sorted(audio_files, key=lambda a: a["start"]):
        begin = float(audio["start"])
        length = audio.get("actual_audio_duration") or audio.get("silence_duration") or 0
        end = begin + float(length)
        if programme_duration:
            end = min(end, float(programme_duration))
        if end <= begin:
            continue
        events.append({
            "id": f"ad{len(events) + 1:03d}",
            "begin": begin,
            "end": end,
            "text": " ".join(str(audio.get("text", "")).split()),
        })
    return events


def build_webvtt(events, disclosure):
    """WebVTT cue file for an HTML <track kind="descriptions">."""
    lines = ["WEBVTT", "", "NOTE", escape(disclosure).replace("-->", "- ->"), ""]
    for event in events:
        lines.append(event["id"])
        lines.append(f"{clock_time(event['begin'])} --> {clock_time(event['end'])}")
        # Cue text must not contain "-->" or blank lines; & and < are escaped.
        lines.append(escape(event["text"]).replace("-->", "- ->"))
        lines.append("")
    return "\n".join(lines)


def build_dapt(events, language_code, stem_filename, disclosure):
    """DAPT As-recorded Script that references the AD stem for each event."""
    lang = language_code or "en-US"
    out = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        f"<!-- {escape(disclosure).replace('--', '- -')} -->",
        "<tt"
        f' xmlns="{TT_NS}"'
        f' xmlns:ttp="{TTP_NS}"'
        f' xmlns:daptm="{DAPTM_NS}"'
        f' ttp:contentProfiles="{DAPT_CONTENT_PROFILE}"'
        ' ttp:timeBase="media"'
        f" xml:lang={quoteattr(lang)}"
        ' daptm:langSrc="zxx"'
        ' daptm:scriptRepresents="visual.nonText"'
        ' daptm:scriptType="asRecorded">',
        "  <body>",
    ]
    for event in events:
        begin, end = clock_time(event["begin"]), clock_time(event["end"])
        out.extend([
            f'    <div xml:id="{event["id"]}" begin="{begin}" end="{end}"'
            ' daptm:represents="visual.nonText">',
            "      <p>",
            f"        <audio src={quoteattr(stem_filename)} type=\"audio/wave\""
            f' clipBegin="{begin}" clipEnd="{end}"/>',
            f"        {escape(event['text'])}",
            "      </p>",
            "    </div>",
        ])
    out.extend(["  </body>", "</tt>", ""])
    return "\n".join(out)


def _q(ns, name):
    return f"{{{ns}}}{name}"


def validate_dapt(document):
    """Return a list of problems (empty when the structure checks pass)."""
    errors = []
    try:
        root = ET.fromstring(document.encode("utf-8"))
    except ET.ParseError as e:
        return [f"not well-formed XML: {e}"]

    if root.tag != _q(TT_NS, "tt"):
        errors.append(f"root element is {root.tag}, expected {{{TT_NS}}}tt")
    profiles = root.get(_q(TTP_NS, "contentProfiles"), "").split()
    if DAPT_CONTENT_PROFILE not in profiles:
        errors.append("ttp:contentProfiles does not include the DAPT content profile designator (5.6.2)")
    if not root.get(_q(XML_NS, "lang")):
        errors.append("xml:lang missing or empty on <tt> (4.1.2)")
    script_type = root.get(_q(DAPTM_NS, "scriptType"))
    if script_type not in SCRIPT_TYPES:
        errors.append(f"daptm:scriptType {script_type!r} is not a DAPT Script Type (4.1.3)")
    represents_root = (root.get(_q(DAPTM_NS, "scriptRepresents")) or "").split()
    if not represents_root:
        errors.append("daptm:scriptRepresents missing on <tt> (4.1.1)")
    for value in represents_root:
        if value not in CONTENT_DESCRIPTORS:
            errors.append(f"daptm:scriptRepresents value {value!r} is not a registered content descriptor")
    time_base = root.get(_q(TTP_NS, "timeBase"))
    if time_base not in (None, "media"):
        errors.append(f"ttp:timeBase {time_base!r}; only 'media' is permitted (5.7.1)")
    for element in root.iter():
        container = element.get("timeContainer")
        if container not in (None, "par"):
            errors.append(f"timeContainer={container!r} on {element.tag}; only 'par' is permitted (5.7.2)")

    body = root.find(_q(TT_NS, "body"))
    if body is None:
        errors.append("no <body> element")
        return errors

    seen_ids = set()
    events = [d for d in body.iter(_q(TT_NS, "div")) if d.get(_q(XML_NS, "id"))]
    if not events:
        errors.append("no Script Events (<div> with xml:id)")
    previous_begin = -1.0
    for div in events:
        event_id = div.get(_q(XML_NS, "id"))
        if event_id in seen_ids:
            errors.append(f"duplicate xml:id {event_id!r}")
        seen_ids.add(event_id)
        begin = parse_clock_time(div.get("begin"))
        end = parse_clock_time(div.get("end"))
        if begin is None or end is None:
            errors.append(f"{event_id}: begin/end missing or not clock time (4.3, 5.7.5)")
        elif end <= begin:
            errors.append(f"{event_id}: end {div.get('end')} is not after begin {div.get('begin')}")
        elif begin < previous_begin:
            errors.append(f"{event_id}: events are not in time order")
        else:
            previous_begin = begin
        represents = div.get(_q(DAPTM_NS, "represents")) or body.get(_q(DAPTM_NS, "represents"))
        if not represents:
            errors.append(f"{event_id}: no daptm:represents (every Script Event needs Represents, 4.3)")
        elif not any(represents == r or represents.startswith(r + ".") for r in represents_root):
            errors.append(f"{event_id}: daptm:represents {represents!r} is not covered by daptm:scriptRepresents (4.7)")
        paragraphs = div.findall(_q(TT_NS, "p"))
        if not paragraphs:
            errors.append(f"{event_id}: no Text object (<p>) (4.4)")
        for p in paragraphs:
            text = "".join(p.itertext()).strip()
            if not text:
                errors.append(f"{event_id}: empty Text object")
            for audio in p.iter(_q(TT_NS, "audio")):
                src = audio.get("src", "")
                if not src:
                    errors.append(f"{event_id}: <audio> without src")
                elif not src.startswith("#") and not audio.get("type"):
                    errors.append(f"{event_id}: external <audio> needs a type attribute (4.9.1)")
                for attr in ("clipBegin", "clipEnd"):
                    if audio.get(attr) is not None and parse_clock_time(audio.get(attr)) is None:
                        errors.append(f"{event_id}: {attr} is not clock time (5.7.5)")
    return errors


def validate_webvtt(document):
    """Return a list of problems with the WebVTT cue file (empty when valid)."""
    errors = []
    lines = document.split("\n")
    if not lines or not (lines[0] == "WEBVTT" or lines[0].startswith("WEBVTT ") or lines[0].startswith("WEBVTT\t")):
        errors.append("first line must be WEBVTT")
    previous_start = -1.0
    cue_count = 0
    for i, line in enumerate(lines):
        if "-->" not in line:
            continue
        parts = line.split()
        if len(parts) < 3 or parts[1] != "-->":
            errors.append(f"line {i + 1}: malformed timing line")
            continue
        times = []
        for value in (parts[0], parts[2]):
            match = VTT_TIME.match(value)
            if not match:
                errors.append(f"line {i + 1}: bad timestamp {value!r}")
                break
            h, m, s, ms = (int(g) for g in match.groups())
            times.append(h * 3600 + m * 60 + s + ms / 1000)
        if len(times) != 2:
            continue
        if times[1] <= times[0]:
            errors.append(f"line {i + 1}: cue end is not after start")
        if times[0] < previous_start:
            errors.append(f"line {i + 1}: cues are not in start-time order")
        previous_start = times[0]
        cue_count += 1
        if i + 1 >= len(lines) or not lines[i + 1].strip():
            errors.append(f"line {i + 1}: cue has no text")
    if cue_count == 0:
        errors.append("no cues")
    return errors
