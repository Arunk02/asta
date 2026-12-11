"""Credentials someone posts: into the Keychain, out of everything else.

His rule (11 Dec): never read a client id, client secret or any credential
back, never keep one in a chat or a session — put it away and use it by name.

One function, `take`, runs where a message first enters (`main._dispatch`):
each credential it finds goes to the Keychain as ``posted/<slot>`` and the text
carries ``⟨secret:posted/<slot>⟩`` from then on, so no chat row, queue, brain
session, memory or log ever holds the value. `mask` does the same without
storing, for text Asta reads from others (tool results) and for the stores and
logs as a backstop. `resolve` turns a placeholder back into its value at the
moment a tool uses it, and `unresolve` takes it out again of what comes back.

Encoded credentials count: a base64 blob is decoded and, when what is inside
is a credential (``user:pass``, ``client_secret=…``, a JWT, a known key
prefix), the whole blob is treated as one. The decoded text is only tested,
never kept or shown.
"""
from __future__ import annotations

import base64
import binascii
import re
from dataclasses import dataclass

PREFIX = "posted/"
PLACEHOLDER = re.compile(r"⟨secret:([A-Za-z0-9_./-]+)⟩")
REMOVED = "⟨secret removed⟩"

_LABEL = (r"client[ _-]?id|client[ _-]?secret|app(?:lication)?[ _-]?secret|secret[ _-]?key|secret"
          r"|pass(?:word|wd|phrase)?|api[ _-]?key|access[ _-]?key(?:[ _-]?id)?|subscription[ _-]?key"
          r"|account[ _-]?key|shared[ _-]?access[ _-]?key|sas[ _-]?token|access[ _-]?token"
          r"|refresh[ _-]?token|id[ _-]?token|auth[ _-]?token|bearer[ _-]?token|token"
          r"|private[ _-]?key|connection[ _-]?string|credentials?")
#: "client_secret: abc", "password=abc", '"token": "abc"', "client id is abc".
_LABELLED = re.compile(
    r"(?P<label>\b(?:" + _LABEL + r"))\b[\"']?"
    r"(?P<sep>\s*[:=]\s*|\s+(?:is|was|=)\s+|\s*:\s*\"|\s*=\s*\")"
    r"[\"']?(?P<value>[^\s\"',;<>]{4,})",
    re.IGNORECASE)
_SHAPES = [
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}")),
    ("github_token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,})")),
    ("slack_token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}")),
    ("api_key", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}")),
    ("aws_access_key_id", re.compile(r"\bA(?:KIA|SIA)[0-9A-Z]{16}\b")),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}")),
    ("private_key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----")),
]
_BEARER = re.compile(r"\b(?P<kind>Bearer|Basic)\s+(?P<value>[A-Za-z0-9\-._~+/]{12,}=*)")
#: AccountKey=…; SharedAccessKey=…; Password=… inside a connection string.
_CONN = re.compile(r"(?P<label>AccountKey|SharedAccessKey|SharedAccessSignature|Password|Pwd)=(?P<value>[^;\s\"']+)",
                   re.IGNORECASE)
#: scheme://user:password@host
_URL_USER = re.compile(r"\b[a-z][a-z0-9+.-]*://[^\s:/@]+:(?P<value>[^\s@/]{3,})@", re.IGNORECASE)
_BLOB = re.compile(r"(?<![A-Za-z0-9+/_-])[A-Za-z0-9+/_-]{24,}={0,2}(?![A-Za-z0-9+/=_-])")

#: Words after "token is" / "password:" that are prose, not a credential.
_PROSE = {"expired", "invalid", "missing", "required", "wrong", "correct", "empty", "needed",
          "working", "rotated", "changed", "generated", "here", "below", "attached", "same",
          "different", "pending", "available", "unavailable", "null", "none", "undefined",
          "redacted", "masked", "hidden", "secret", "token", "password", "request", "from"}


@dataclass
class Found:
    slot: str          # posted/<slot> in the Keychain
    value: str
    start: int
    end: int


def slot(label: str) -> str:
    """clientSecret / Client-Secret / client secret -> client_secret."""
    s = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", label.strip())
    return re.sub(r"[^a-z0-9]+", "_", s.lower()).strip("_") or "secret"


def _value_ok(label: str, value: str, sep: str) -> bool:
    v = value.strip("\"'.)(")
    if len(v) < 4 or PLACEHOLDER.fullmatch(v) or v == REMOVED:
        return False
    if v.lower() in _PROSE:
        return False
    if re.search(r"[(){}$\[\]]", v) or re.fullmatch(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+", v):
        return False                          # code or a template: os.environ.get(…), {{secret}}
    loose = sep.strip().lower() in ("is", "was", "")
    if v.isalpha() and v.islower() and len(v) <= 12:
        return False                          # "token: please", "password is reset"
    if loose and not re.search(r"\d", v) and len(v) < 16:
        return False                          # "the token is Expired" reads as prose
    if slot(label) == "token" and len(v) < 8:
        return False
    return True


def _decodes_to_credential(blob: str) -> bool:
    raw = blob.strip("=")
    for pad in (raw + "=" * (-len(raw) % 4),):
        for dec in (base64.b64decode, base64.urlsafe_b64decode):
            try:
                text = dec(pad.encode()).decode("utf-8")
            except (binascii.Error, ValueError, UnicodeDecodeError):
                continue
            if not text or sum(c.isprintable() or c in "\r\n\t" for c in text) < 0.95 * len(text):
                continue
            if re.fullmatch(r"[^\s:]{2,}:[^\s]{4,}", text.strip()):        # user:password
                return True
            if any(m for m in _LABELLED.finditer(text) if _value_ok(m["label"], m["value"], m["sep"])):
                return True
            if any(p.search(text) for _, p in _SHAPES):
                return True
    return False


def find(text: str) -> list[Found]:
    """Every credential in `text`, left to right, not overlapping."""
    if not text:
        return []
    hits: list[Found] = []
    for name, pat in _SHAPES:
        hits += [Found(name, m.group(0), m.start(), m.end()) for m in pat.finditer(text)]
    for m in _BEARER.finditer(text):
        v = m["value"]
        if m["kind"].lower() == "basic" and not _decodes_to_credential(v):
            continue                          # "Basic authentication"
        if m["kind"].lower() == "bearer" and (v.isalpha() or len(v) < 16):
            continue                          # "Bearer tokenization"
        hits.append(Found(f"{m['kind'].lower()}_token", v, m.start("value"), m.end("value")))
    hits += [Found(slot(m["label"]), m["value"], m.start("value"), m.end("value"))
             for m in _CONN.finditer(text)]
    hits += [Found("url_password", m["value"], m.start("value"), m.end("value"))
             for m in _URL_USER.finditer(text)]
    for m in _LABELLED.finditer(text):
        if _value_ok(m["label"], m["value"], m["sep"]):
            v = m["value"].rstrip(".)(")
            hits.append(Found(slot(m["label"]), v, m.start("value"), m.start("value") + len(v)))
    for m in _BLOB.finditer(text):
        if _decodes_to_credential(m.group(0)):
            hits.append(Found("encoded_credential", m.group(0), m.start(), m.end()))
    # A placeholder is not a credential ("⟨secret:posted/x⟩" reads as one).
    kept = [(m.start(), m.end()) for m in PLACEHOLDER.finditer(text)]
    kept += [(m.start(), m.end()) for m in re.finditer(re.escape(REMOVED), text)]
    hits = [h for h in hits if not any(h.start < e and s < h.end for s, e in kept)]
    hits.sort(key=lambda h: (h.start, -(h.end - h.start)))
    out: list[Found] = []
    for h in hits:
        if out and h.start < out[-1].end:
            continue
        out.append(h)
    return out


# --- the Keychain, behind seams tests replace ---------------------------------

def _put(name: str, value: str) -> bool:
    from . import keychain
    return keychain.enabled() and keychain.put(name, value)


def _get(name: str) -> str:
    from . import keychain
    return keychain.get(name) if keychain.enabled() else ""


def _name_for(base: str, value: str, taken: dict[str, str]) -> str:
    """posted/<slot>; a different value already under it gets _2, _3 …"""
    for i in range(1, 50):
        name = PREFIX + (base if i == 1 else f"{base}_{i}")
        if taken.get(name) == value:
            return name
        if name in taken:
            continue
        held = _get(name)
        if not held or held == value:
            return name
    return PREFIX + base


@dataclass
class Taken:
    text: str
    saved: list[str]         # Keychain names stored
    lost: list[str]          # slots removed but not stored (Keychain off/failed)

    def note(self) -> str:
        if self.saved and not self.lost:
            return ("🔒 Saved to the Keychain, not kept in chat: " + ", ".join(self.saved)
                    + ". I use it by that name and never show it.")
        if self.lost:
            cmds = "\n".join(f'  python -m app.keychain set "{PREFIX}{s}"' for s in self.lost)
            head = f"🔒 Saved: {', '.join(self.saved)}. " if self.saved else "🔒 "
            return (head + "Removed from your message but NOT stored (the Keychain did not take it): "
                    + ", ".join(self.lost) + ". Store it from a terminal in ~/help/asta (it prompts, "
                    "nothing is shown):\n" + cmds)
        return ""

    def brief(self) -> str:
        """For the brain: what Asta already did with the credentials in this message."""
        parts = []
        if self.saved:
            parts.append("already saved to the Keychain as " + ", ".join(self.saved)
                         + " — pass the ⟨secret:…⟩ placeholder to a tool to use it")
        if self.lost:
            parts.append("removed but not stored: " + ", ".join(self.lost))
        return "[Asta: credentials in this message were " + "; ".join(parts) + ". Never ask for or show the value.]"


def take(text: str) -> Taken:
    """Store every credential in `text` and give the text back with placeholders."""
    hits = find(text or "")
    if not hits:
        return Taken(text, [], [])
    taken: dict[str, str] = {}
    saved: list[str] = []
    lost: list[str] = []
    out = text
    for h in reversed(hits):
        name = _name_for(h.slot, h.value, taken)
        if taken.get(name) == h.value or _put(name, h.value):
            taken[name] = h.value
            if name not in saved:
                saved.append(name)
            out = out[:h.start] + f"⟨secret:{name}⟩" + out[h.end:]
        else:
            lost.append(h.slot)
            out = out[:h.start] + REMOVED + out[h.end:]
    saved.reverse()
    lost.reverse()
    return Taken(out, saved, lost)


def mask(text: str) -> str:
    """Credentials in `text` replaced by REMOVED. Stores nothing."""
    if not isinstance(text, str) or not text:
        return text
    hits = find(text)
    for h in reversed(hits):
        text = text[:h.start] + REMOVED + text[h.end:]
    return text


def mask_any(obj):
    """mask() through strings, lists and dicts (a tool's result)."""
    if isinstance(obj, str):
        return mask(obj)
    if isinstance(obj, list):
        return [mask_any(x) for x in obj]
    if isinstance(obj, tuple):
        return tuple(mask_any(x) for x in obj)
    if isinstance(obj, dict):
        return {k: mask_any(v) for k, v in obj.items()}
    return obj


def resolve(obj, used: dict[str, str] | None = None):
    """Placeholders -> values, for the tool about to use them. `used` collects
    what was put in, so `unresolve` can take it out of the answer."""
    used = {} if used is None else used
    if isinstance(obj, str):
        def put_back(m):
            value = _get(m.group(1))
            if not value:
                return m.group(0)
            used[m.group(1)] = value
            return value
        return PLACEHOLDER.sub(put_back, obj)
    if isinstance(obj, list):
        return [resolve(x, used) for x in obj]
    if isinstance(obj, dict):
        return {k: resolve(v, used) for k, v in obj.items()}
    return obj


def unresolve(obj, used: dict[str, str]):
    """Values put in by `resolve` -> their placeholders again, then mask()."""
    if isinstance(obj, str):
        for name, value in sorted(used.items(), key=lambda kv: -len(kv[1])):
            obj = obj.replace(value, f"⟨secret:{name}⟩")
        return mask(obj)
    if isinstance(obj, list):
        return [unresolve(x, used) for x in obj]
    if isinstance(obj, tuple):
        return tuple(unresolve(x, used) for x in obj)
    if isinstance(obj, dict):
        return {k: unresolve(v, used) for k, v in obj.items()}
    return obj


def posted(label: str) -> str:
    """The value posted under this label (clientSecret, client_secret …), or ''."""
    return _get(PREFIX + slot(label))
