"""Read explicitly selected local credentials without executing shell syntax."""

from pathlib import Path

ALLOWED = {
    "HKGAI_KEY", "HKGAI_URL", "HKGAI_MODEL_NAME", "LLM_API_KEY", "LLM_BASE_URL",
    "LLM_MODEL", "LLM_TIMEOUT_S", "LLM_MAX_TOKENS", "LLM_TRUST_ENV", "SANDBOX_IMAGE",
    "LLM_EXTRA_BODY", "DDGS_PROXY",
}


def read_env_file(path: str | Path) -> dict[str, str]:
    values = {}
    for number, raw in enumerate(Path(path).read_text(encoding="utf-8-sig").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        key, separator, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if not separator or key not in ALLOWED:
            raise ValueError(f"Unsupported environment setting at line {number}")
        if value.startswith(("'", '"')):
            if len(value) < 2 or value[-1] != value[0]:
                raise ValueError(f"Unclosed environment value at line {number}")
            value = value[1:-1]
        else:
            value = value.partition(" #")[0].rstrip()
        values[key] = value
    # An explicitly selected provider alias must override an ambient canonical value.
    for canonical, alias in (("LLM_API_KEY", "HKGAI_KEY"), ("LLM_BASE_URL", "HKGAI_URL"),
                             ("LLM_MODEL", "HKGAI_MODEL_NAME")):
        selected = values.get(canonical) or values.get(alias)
        if selected:
            values[canonical] = selected
    return values
