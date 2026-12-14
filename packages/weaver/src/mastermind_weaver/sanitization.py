"""Remove credential values from operational text and note inputs."""
import re

PRIVATE_KEY = re.compile(r"-----BEGIN [^-]*PRIVATE KEY-----[\s\S]*?(?:-----END [^-]*PRIVATE KEY-----|$)")
KEY_VALUE = re.compile(r"(?im)^(\s*(?:(?:const|let|var|export)\s+)?['\"]?(?:api[_-]?key|password|passwd|token|secret|authorization|access[_-]?key)['\"]?\s*[:=]).*$")


def scrub(text):
    text = PRIVATE_KEY.sub("[private key omitted]", text)
    text = KEY_VALUE.sub(r"\1 [secret value omitted]", text)
    text = re.sub(r'''(?i)(["'](?:api[_-]?key|password|passwd|token|secret|authorization|access[_-]?key)["']\s*:\s*)"(?:\\.|[^"\\])*"''',
                  r'\1"[secret value omitted]"', text)
    text = re.sub(r"(?i)\bBearer\s+[A-Za-z0-9_./+=-]+", "Bearer [omitted]", text)
    text = re.sub(r"\b(?:AIza[A-Za-z0-9_-]{35}|sk-[A-Za-z0-9_-]{16,})\b", "[provider key omitted]", text)
    return text
