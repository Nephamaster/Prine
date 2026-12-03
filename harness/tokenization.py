from __future__ import annotations

import math
import re
from functools import lru_cache
from typing import Any

DEFAULT_TOKENIZER_MODEL = "gpt-4o-mini"

try:  # pragma: no cover - optional dependency in minimal environments
    import tiktoken as _tiktoken
except Exception:  # pragma: no cover
    _tiktoken = None

_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\u3000-\u303f\uff00-\uffef]")


class _FallbackEncoding:
    """Deterministic offline tokenizer fallback when tiktoken or its cache is unavailable."""

    def encode(self, text: str) -> list[str]:
        if not text:
            return []
        # Split into small deterministic chunks approximating BPE density:
        # ~1.5 CJK chars/token, ~4 ASCII chars/token.
        tokens: list[str] = []
        buf: list[str] = []
        for ch in text:
            if _CJK_RE.match(ch):
                if buf:
                    tokens.extend(_chunk_ascii("".join(buf)))
                    buf.clear()
                tokens.append(ch)
            else:
                buf.append(ch)
        if buf:
            tokens.extend(_chunk_ascii("".join(buf)))
        return tokens

    def decode(self, tokens: list[str]) -> str:
        return "".join(tokens)


def _chunk_ascii(segment: str) -> list[str]:
    if not segment:
        return []
    out: list[str] = []
    i = 0
    n = len(segment)
    while i < n:
        out.append(segment[i : i + 4])
        i += 4
    return out


@lru_cache(maxsize=8)
def get_encoding(model_name: str = DEFAULT_TOKENIZER_MODEL) -> Any:
    if _tiktoken is not None:
        try:
            return _tiktoken.encoding_for_model(model_name)
        except Exception:
            try:
                return _tiktoken.get_encoding("cl100k_base")
            except Exception:
                pass
    return _FallbackEncoding()


def count_tokens(text: str, *, model_name: str = DEFAULT_TOKENIZER_MODEL) -> int:
    if not text:
        return 0
    enc = get_encoding(model_name)
    try:
        return len(enc.encode(text))
    except Exception:
        cjk = len(_CJK_RE.findall(text))
        other = max(0, len(text) - cjk)
        return cjk + math.ceil(other / 4)


def truncate_tokens(text: str, limit_tokens: int, *, model_name: str = DEFAULT_TOKENIZER_MODEL) -> str:
    if not text or limit_tokens <= 0:
        return ""
    enc = get_encoding(model_name)
    try:
        tokens = enc.encode(text)
        if len(tokens) <= limit_tokens:
            return text
        return enc.decode(tokens[:limit_tokens])
    except Exception:
        # Conservative fallback
        return text[: max(1, limit_tokens * 3)]
