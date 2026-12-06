"""
Logging di wadachi.

REGOLA FERREA: mai loggare su stdout — è il canale del protocollo MCP (stdio).
Tutto va su stderr (solo WARNING+) e su file rotante in <brain>/logs/wadachi.log
(livello da $WADACHI_LOG, default INFO) — così un utente può allegare un log
leggibile a una segnalazione senza rumore in console.
"""

import logging
import logging.handlers
import os
import re
import sys
from pathlib import Path

_FMT = "%(asctime)s %(levelname)-7s %(name)s: %(message)s"

# Pattern di redazione per W15 (nessun segreto nei log / stderr / traceback).
_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # Blocchi chiave privata PEM (multiriga)
    (
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
        ),
        "[REDACTED]",
    ),
    # Authorization / Bearer token (JWT o token opachi)
    (
        re.compile(r"(?i)\b(Bearer\s+)[A-Za-z0-9._~+/=-]{8,}"),
        r"\1[REDACTED]",
    ),
    # Prefissi API key noti (OpenAI/Anthropic, GitHub, Google, Slack, PyPI)
    (
        re.compile(
            r"\b(?:sk-[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9_]{16,}|"
            r"AIza[0-9A-Za-z_-]{20,}|xox[baprs]-[0-9A-Za-z-]{10,}|"
            r"pypi-[A-Za-z0-9_-]{16,})\b"
        ),
        "[REDACTED]",
    ),
    # Coppie chiave=valore / chiave: valore per credenziali
    (
        re.compile(
            r"(?i)\b(password|passwd|secret|api_key|apikey|access_token|"
            r"refresh_token|private_key|auth_token|token)(\s*[:=]\s*)"
            r"(?:'[^']*'|\"[^\"]*\"|[^\s,;}{\]]+)"
        ),
        r"\1\2[REDACTED]",
    ),
)


def redact_secrets(text: str) -> str:
    """Maschera credenziali, token e chiavi private prima che tocchino log o stderr."""
    if not text:
        return text
    out = text
    for pat, repl in _SECRET_PATTERNS:
        out = pat.sub(repl, out)
    return out


class RedactingFormatter(logging.Formatter):
    """Formatter che applica `redact_secrets` sull'intera riga formattata,
    inclusi eventuali messaggi e traceback di eccezioni."""

    def format(self, record: logging.LogRecord) -> str:
        return redact_secrets(super().format(record))


def get_logger(name: str = "wadachi") -> logging.Logger:
    return logging.getLogger(name)


def setup(brain_dir: Path | str | None = None) -> logging.Logger:
    """Configura il logger 'wadachi' (idempotente)."""
    log = logging.getLogger("wadachi")
    if log.handlers:                      # già configurato
        return log

    level = os.environ.get("WADACHI_LOG", "INFO").upper()
    log.setLevel(getattr(logging, level, logging.INFO))
    formatter = RedactingFormatter(_FMT)

    err = logging.StreamHandler(sys.stderr)   # MAI stdout: è il canale MCP
    err.setLevel(logging.WARNING)
    err.setFormatter(formatter)
    log.addHandler(err)

    if brain_dir:
        try:
            logs_dir = Path(brain_dir) / "logs"
            logs_dir.mkdir(parents=True, exist_ok=True)
            fh = logging.handlers.RotatingFileHandler(
                logs_dir / "wadachi.log", maxBytes=1_000_000, backupCount=3,
                encoding="utf-8",
            )
            fh.setFormatter(formatter)
            log.addHandler(fh)
        except OSError as e:              # brain su volume read-only: si degrada
            log.warning("impossibile aprire il file di log: %s", e)

    return log
