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
