"""Takes keys, tokens and passwords out of log lines (stdin to stdout). Workflow logs of a public repository are public.
Run it on whole lines, before anything cuts them: half a database address still holds the password."""
import re
import sys

PATTERNS = [
    (r"\bcri_[a-z]+_[A-Za-z0-9_-]{8,}", "[key]"),
    (r"\bwhsec_[A-Za-z0-9_-]+", "[webhook secret]"),
    (r"\b(postgres(?:ql)?|https?|wss?)://[^\s/@]*:[^\s@]*(@|$|(?=\s))", r"\1://[login]@"),
    (r"\b(?:0x)?[0-9a-fA-F]{64}\b", "[64 digits]"),            # a private key; a transaction hash goes too
    (r"\b(ya29\.|eyJ)[A-Za-z0-9._-]{20,}", "[token]"),
    (r"(?i)\b(bearer|password|passwd|secret|api[_-]?key|token)(\"?\s*[=: ]\s*\"?)[^\s\"',}]{6,}", r"\1\2[hidden]"),
    (r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*", "[private key]"),
]


def clean(line: str) -> str:
    for p, r in PATTERNS:
        line = re.sub(p, r, line)
    return line


if __name__ == "__main__":
    for raw in sys.stdin:
        sys.stdout.write(clean(raw))
