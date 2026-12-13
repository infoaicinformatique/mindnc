import time

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from pbkb.mcp_server import OidcTokenVerifier

ISS = "http://auth.test/application/o/open-webui/"
AUD = "client-owui"


@pytest.fixture(scope="module")
def keys():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048), \
        rsa.generate_private_key(public_exponent=65537, key_size=2048)


def tok(key, **over):
    claims = {"iss": ISS, "aud": AUD, "sub": "x", "exp": int(time.time()) + 300, "email": "Ada@pbcannes.org",
              "azp": AUD}
    claims.update(over)
    claims = {k: v for k, v in claims.items() if v is not None}
    return jwt.encode(claims, key, algorithm="RS256")


def test_jeton_valide(keys):
    good, _ = keys
    v = OidcTokenVerifier(ISS, AUD, key_for=lambda t: good.public_key())
    at = v.verify(tok(good))
    assert at is not None and at.claims["oidc_email"] == "Ada@pbcannes.org" and at.scopes == ["kb"]
    assert v.jwks_url == ISS + "jwks/"


@pytest.mark.parametrize("over", [{"aud": "autre"}, {"iss": "http://pirate/"}, {"exp": int(time.time()) - 10},
                                  {"email": None}, {"email": "pas-un-email"}, {"exp": None}])
def test_jetons_refuses(keys, over):
    good, _ = keys
    v = OidcTokenVerifier(ISS, AUD, key_for=lambda t: good.public_key())
    assert v.verify(tok(good, **over)) is None


def test_mauvaise_signature_ou_algorithme(keys):
    good, other = keys
    v = OidcTokenVerifier(ISS, AUD, key_for=lambda t: good.public_key())
    assert v.verify(tok(other)) is None                                   # autre clé
    hs = jwt.encode({"iss": ISS, "aud": AUD, "exp": int(time.time()) + 60, "email": "a@b.c"}, "secret-partage-assez-long-pour-hs256", algorithm="HS256")
    assert v.verify(hs) is None                                           # HS256 refusé
    assert v.verify("pbkb_pas-un-jwt") is None
