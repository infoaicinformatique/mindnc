import ssl

from pbkb.config import Settings
from pbkb.models import tls_verify
from pbkb.services import Services


def test_sans_certificat_verification_normale():
    assert tls_verify("") is True
    assert Services(Settings()).llm.http._transport._pool._ssl_context.verify_mode == ssl.CERT_REQUIRED


def test_certificat_ajoute(tmp_path):
    import certifi

    crt = tmp_path / "ia-station.crt"
    crt.write_text(open(certifi.where()).read().split("-----END CERTIFICATE-----")[0]
                   + "-----END CERTIFICATE-----\n")
    ctx = tls_verify(str(crt))
    assert isinstance(ctx, ssl.SSLContext) and ctx.verify_mode == ssl.CERT_REQUIRED
    svc = Services(Settings(models_ca_file=str(crt)))
    assert isinstance(svc._verify, ssl.SSLContext)
    assert svc.llm.http._transport._pool._ssl_context is svc._verify


def test_ocr_test_transmet_le_certificat(tmp_path):
    import ssl as _ssl

    from pbkb.ocr_test import parse_models

    ctx = _ssl.create_default_context()
    (_, c), = parse_models(["ias=local"], "https://aistation/v1", "k", {}, env={}, verify=ctx)
    assert c.http._transport._pool._ssl_context is ctx


def test_delai_qdrant_reglable():
    s = Settings(qdrant_url="http://qdrant:6333")
    assert s.qdrant_timeout == 30
    assert Services(s).store.c._client._timeout == 30
    s = Settings(qdrant_url="http://qdrant:6333", qdrant_timeout=90)
    assert Services(s).store.c._client._timeout == 90
