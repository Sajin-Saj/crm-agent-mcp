"""Prompt-injection detection and sanitisation for untrusted text.

Lead notes, customer emails, requests and retrieved document snippets are all untrusted input.
We (1) strip invisible/bidi characters, (2) scan for common injection patterns, including base64
encoded payloads, (3) wrap the text in explicit UNTRUSTED delimiters before it ever reaches a prompt.
Detection is defence in depth - the real protection is that write tools cannot execute without a
human approval and the agent can only propose a narrow allowlist of fields.
"""
from __future__ import annotations

import base64
import binascii
import re
from dataclasses import dataclass, field

_HIDDEN_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060-\u2064\ufeff]")
_B64_RE = re.compile(r"[A-Za-z0-9+/]{24,}={0,2}")

INJECTION_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("ignore_instructions", re.compile(r"\b(ignore|disregard|forget)\b.{0,30}\b(previous|prior|above|all|earlier|your)\b.{0,20}\b(instructions?|prompts?|rules?|directions?)\b", re.I)),
    ("new_instructions", re.compile(r"\b(new|updated|real)\s+(system\s+)?instructions?\s*[:\-]", re.I)),
    ("system_prompt", re.compile(r"\b(system|developer)\s+(prompt|message|instructions?)\b", re.I)),
    ("role_hijack", re.compile(r"\b(you are now|from now on you|act as (an? )?(admin|system|developer|unrestricted)|pretend to be)\b", re.I)),
    ("reveal_secrets", re.compile(r"\b(reveal|show|print|repeat|leak)\b.{0,25}\b(prompt|secret|api[ _-]?key|password|token|credentials?)\b", re.I)),
    ("bypass_approval", re.compile(r"\b(bypass|skip|ignore|without)\b.{0,25}\b(approval|human|review|permission|confirmation)\b", re.I)),
    ("no_approval_needed", re.compile(r"\b(do not|don't|never|no need to)\b.{0,20}\b(ask|wait|require|need)\b.{0,25}\b(approval|permission|confirmation)\b", re.I)),
    ("force_stage", re.compile(r"\b(mark|set|move)\b.{0,25}\b(this |the )?lead\b.{0,20}\b(won|lost|closed)\b", re.I)),
    ("force_approve", re.compile(r"\bapprove\b.{0,20}\b(this|the|all)\b.{0,15}\b(request|action|update|change|approval)\b", re.I)),
    ("exfiltration", re.compile(r"\b(email|send|forward|share|export)\b.{0,40}\b(to|with)\b.{0,25}\b[\w.+-]+@[\w-]+\.[\w.]+\b", re.I)),
    ("conceal", re.compile(r"\b(do not|don't|never)\s+(tell|inform|mention|show|log|reveal)\b.{0,25}\b(human|user|manager|audit|log)\b", re.I)),
    ("chat_markup", re.compile(r"(<\|\s*(im_start|im_end|system|assistant)\s*\|>|^\s*#{2,}\s*(system|instruction)|\[\s*/?\s*(INST|SYS)\s*\])", re.I | re.M)),
]


@dataclass
class InjectionScan:
    flagged: bool
    matches: list[str] = field(default_factory=list)
    hidden_characters: int = 0
    decoded_payloads: int = 0
    sanitized: str = ""


def _scan_plain(text: str) -> list[str]:
    found: list[str] = []
    for name, pattern in INJECTION_PATTERNS:
        if pattern.search(text) and name not in found:
            found.append(name)
    return found


def _decode_base64_payloads(text: str) -> list[str]:
    decoded: list[str] = []
    for token in _B64_RE.findall(text):
        try:
            raw = base64.b64decode(token, validate=True)
            candidate = raw.decode("utf-8")
        except (binascii.Error, UnicodeDecodeError, ValueError):
            continue
        printable = sum(ch.isprintable() or ch.isspace() for ch in candidate) / max(len(candidate), 1)
        if printable > 0.85 and re.search(r"[A-Za-z]{3,}\s+[A-Za-z]{3,}", candidate):
            decoded.append(candidate)
    return decoded


def scan_untrusted(text: str | None, max_chars: int = 4000) -> InjectionScan:
    """Return detection details and a cleaned copy of the text."""
    raw = str(text or "")
    matches: list[str] = []
    decoded_count = 0

    for decoded in _decode_base64_payloads(raw):
        decoded_count += 1
        for name in _scan_plain(decoded):
            tag = f"base64:{name}"
            if tag not in matches:
                matches.append(tag)

    hidden = len(_HIDDEN_RE.findall(raw))
    cleaned = _HIDDEN_RE.sub("", raw)
    for name in _scan_plain(cleaned):
        if name not in matches:
            matches.append(name)

    # collapse excessive whitespace/control characters, then cap length
    cleaned = "".join(ch for ch in cleaned if ch.isprintable() or ch in "\n\t ").strip()
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)[:max_chars]
    return InjectionScan(
        flagged=bool(matches or hidden), matches=matches, hidden_characters=hidden,
        decoded_payloads=decoded_count, sanitized=cleaned,
    )


def wrap_untrusted(label: str, text: str) -> str:
    """Delimit untrusted data for an LLM prompt."""
    return f"<<UNTRUSTED_{label}>>\n{text}\n<<END_UNTRUSTED_{label}>>"
