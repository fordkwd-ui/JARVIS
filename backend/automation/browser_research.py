"""Untrusted web content sanitization, CAPTCHA/auth gate detection, and cited research helpers."""

from __future__ import annotations

import re

from pydantic import BaseModel, Field

from backend.security.sanitization import sanitize_untrusted_text

_CAPTCHA_OR_GATE_PATTERNS = (
    re.compile(r"\bg-recaptcha\b|recaptcha/api\.js", re.IGNORECASE),
    re.compile(r"\bhcaptcha\b|hcaptcha\.com/1/api\.js", re.IGNORECASE),
    re.compile(r"\bcf-turnstile\b|challenges\.cloudflare\.com", re.IGNORECASE),
    re.compile(r"\bverify\s+you\s+are\s+human\b|\bi\s+am\s+not\s+a\s+robot\b", re.IGNORECASE),
    re.compile(r"\battention\s+required!\s*\|\s*cloudflare\b", re.IGNORECASE),
)

_AUTH_WALL_TEXT_PATTERNS = (
    re.compile(r"\bsign\s+in\s+to\s+continue\b|\blog\s+in\s+to\s+view\b", re.IGNORECASE),
)


class ExtractedSourceFact(BaseModel):
    url: str
    title: str
    retrieved_at_utc: str
    status_code: int | None = None
    verified_excerpt: str
    headings: list[str] = Field(default_factory=list)
    untrusted_data: bool = True
    injection_warnings: list[str] = Field(default_factory=list)


class SourceComparisonReport(BaseModel):
    query: str
    retrieved_at_utc: str
    sources_attempted: int
    sources_verified: int
    sources: list[ExtractedSourceFact] = Field(default_factory=list)
    failed_sources: list[dict[str, str]] = Field(default_factory=list)
    shared_terms: list[str] = Field(default_factory=list)
    ai_interpretation: str | None = None
    ai_interpretation_provider: str | None = None
    interpretation_disclaimer: str = (
        "Verified source excerpts above are raw untrusted webpage extracts with exact retrieval "
        "timestamps; any AI interpretation is separated and unverified beyond the cited sources."
    )


def sanitize_untrusted_web_text(raw_text: str) -> tuple[str, list[str]]:
    """Strip zero-width obfuscation and neutralize/flag embedded prompt-injection lines."""
    return sanitize_untrusted_text(raw_text)


def detect_gate_or_captcha(
    *,
    url: str,
    title: str,
    html: str,
    text: str,
    status_code: int | None,
) -> str | None:
    """Detect CAPTCHA, anti-bot challenges, or authentication gates (fail closed)."""
    if status_code in {401, 403, 429}:
        return f"Access blocked with HTTP {status_code} at {url}."

    combined_dom = f"{title}\n{html[:20000]}"
    for pat in _CAPTCHA_OR_GATE_PATTERNS:
        if pat.search(combined_dom) or pat.search(text[:5000]):
            return f"CAPTCHA or anti-bot verification gate detected on {url}."

    lower_url = url.lower()
    if any(tok in lower_url for tok in ("/login", "/signin", "/oauth/authorize")):
        for pat in _AUTH_WALL_TEXT_PATTERNS:
            if pat.search(text[:2000]):
                return f"Authentication wall detected on {url}."
    return None


def compute_shared_keywords(sources: list[ExtractedSourceFact], *, top_k: int = 12) -> list[str]:
    """Deterministically identify terms corroborated across >= 2 retrieved sources."""
    if len(sources) < 2:
        return []
    stopwords = frozenset(
        {
            "about",
            "after",
            "against",
            "among",
            "because",
            "between",
            "could",
            "first",
            "found",
            "https",
            "other",
            "should",
            "since",
            "their",
            "there",
            "these",
            "those",
            "through",
            "under",
            "using",
            "where",
            "which",
            "while",
            "would",
        }
    )
    doc_tokens: list[set[str]] = []
    for src in sources:
        toks = {
            t
            for t in re.findall(r"[a-z]{5,}", f"{src.title} {src.verified_excerpt}".lower())
            if t not in stopwords
        }
        doc_tokens.append(toks)

    counts: dict[str, int] = {}
    for toks in doc_tokens:
        for tok in toks:
            counts[tok] = counts.get(tok, 0) + 1

    shared = [(cnt, tok) for tok, cnt in counts.items() if cnt >= 2]
    shared.sort(key=lambda item: (-item[0], item[1]))
    return [tok for _, tok in shared[:top_k]]
