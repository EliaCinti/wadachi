"""W15 — Nessun segreto né payload sensibile nei log (wadachi.log / stderr).

Verifica sia che `_instrumented` in `wadachi/server.py` non scarichi `args`/`kwargs`
in chiaro su eccezione, sia che il formatter di `wadachi/log.py` rediga token,
chiavi API, Bearer JWT, password e blocchi PEM anche se compaiono in un messaggio
o in un traceback.
"""

import importlib
import logging

import pytest

from wadachi.log import redact_secrets, setup as log_setup


def test_redact_secrets_masks_tokens_keys_passwords_and_pem():
    samples = [
        ("Authorization: Bearer eyJhbGciOiJFZERTQSJ9.eyJzdWIiOiJhZ2VudCJ9.sig12345", "eyJhbGciOiJFZERTQSJ9"),
        ("token=super_secret_token_998877", "super_secret_token_998877"),
        ("password: 'my-real-password-42'", "my-real-password-42"),
        ("api_key=sk-proj-abc1234567890xyz987654", "sk-proj-abc1234567890xyz987654"),
        ("ghp_1234567890abcdef1234567890abcdef1234", "ghp_1234567890abcdef1234567890abcdef1234"),
        ("pypi-AgEIcHlwaS5vcmcCJDEyMzQ1Njc4OTA", "pypi-AgEIcHlwaS5vcmcCJDEyMzQ1Njc4OTA"),
        (
            "-----BEGIN PRIVATE KEY-----\nMC4CAQAwBQYDK2VwBCIEIFakeSecretKeyBytes\n-----END PRIVATE KEY-----",
            "IFakeSecretKeyBytes",
        ),
    ]
    for raw, secret in samples:
        out = redact_secrets(raw)
        assert secret not in out, f"segreto non redatto in: {out!r}"
        assert "[REDACTED]" in out


def test_tool_exception_log_never_dumps_raw_args_or_secrets(tmp_path, monkeypatch, capsys):
    """W15: se un tool MCP solleva un'eccezione, né `wadachi.log` né `stderr`
    devono contenere gli argomenti grezzi o eventuali segreti nel messaggio."""
    brain = tmp_path / "brain"
    monkeypatch.setenv("BRAIN_DIR", str(brain))

    # Reset logger handlers so setup attaches fresh handlers pointing at tmp brain
    root_log = logging.getLogger("wadachi")
    for h in list(root_log.handlers):
        root_log.removeHandler(h)
        h.close()

    import wadachi.server as srv
    importlib.reload(srv)

    secret_content = "dato riservato con Bearer eyJhbGciOiJFZERTQSJ9.payload.sigXYZ e password=segretissimo"

    def boom(*_a, **_kw):
        raise RuntimeError(f"fallimento simulato su {secret_content}")

    monkeypatch.setattr(srv.store, "store_memory", boom)

    with pytest.raises(RuntimeError):
        srv.store_memory(content=secret_content, title="Titolo Privato 999", project="p")

    stderr_out = capsys.readouterr().err
    log_text = (brain / "logs" / "wadachi.log").read_text(encoding="utf-8")
    combined = stderr_out + "\n" + log_text

    assert "Titolo Privato 999" not in combined
    assert "eyJhbGciOiJFZERTQSJ9" not in combined
    assert "segretissimo" not in combined
    assert "(args=" not in combined
    assert "kwargs_keys=['content', 'project', 'title']" in log_text
    assert "store_memory" in log_text


def test_log_setup_redacts_direct_warning_and_exception_messages(tmp_path):
    brain = tmp_path / "brain2"
    logger = logging.getLogger("wadachi")
    for h in list(logger.handlers):
        logger.removeHandler(h)
        h.close()

    log = log_setup(brain)
    log.warning("auth failed with Bearer eyJfakeHeader.eyJfakeBody.fakeSig and api_key=sk-1234567890abcdef")

    log_text = (brain / "logs" / "wadachi.log").read_text(encoding="utf-8")
    assert "eyJfakeHeader" not in log_text
    assert "sk-1234567890abcdef" not in log_text
    assert "[REDACTED]" in log_text
