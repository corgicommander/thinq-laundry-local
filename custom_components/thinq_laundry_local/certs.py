"""The certificates. All of this blocks, so it runs in an executor.

A machine fetches our certificate authority (CA) when it is set up, and again after a power cut, and trusts nothing else in
between. If the CA were lost, the machines would stay away until then at least, so it is kept in Home Assistant's storage and its backups.
"""

from __future__ import annotations

import os
import ssl
import tempfile
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from .const import BROKERS, SETUP_HOST

LIFE = timedelta(days=7300)  # 20 years; ends before 2050, when certificates change how they write the date
BACKDATE = timedelta(days=30)
MOST_NAMES = 40

type Authority = dict[str, str]  # "certificate" and "key", as PEM


def new_authority() -> Authority:
    """Make a CA."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = _name("ThinQ Laundry Local CA")
    usage = x509.KeyUsage(False, False, False, False, False, True, True, False, False)  # certificates and CRLs
    certificate = (
        _builder(name, name, key.public_key())
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(usage, critical=True)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .sign(key, hashes.SHA256())
    )
    return {"certificate": _pem(certificate), "key": _key_pem(key).decode()}


def sign_request(authority: Authority, request: str) -> str:
    """Sign a machine's certificate request. Raises ValueError if it isn't one."""
    csr = x509.load_pem_x509_csr(request.encode())
    if not csr.is_signature_valid:
        raise ValueError("the signature of the request is wrong")
    issuer, key = _load(authority)
    return _pem(
        _builder(csr.subject, issuer.subject, csr.public_key())
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CLIENT_AUTH]), critical=False)
        .sign(key, hashes.SHA256())
    )


class Certificates:
    """TLS for our servers, with a certificate for every name a machine asks for.

    The Wi-Fi modules are old: they need TLS versions and ciphers that are off by default nowadays. These settings apply to
    our ports only, which carry nothing but the state of the laundry.
    """

    def __init__(self, authority: Authority, asked: Callable[[str], object], failed: Callable[[str], object]) -> None:
        """`asked` is told the names machines ask for, `failed` why a connection didn't come about."""
        self._issuer, self._ca_key = _load(authority)
        self._key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self._asked, self._failed = asked, failed
        self._by_name: dict[str, ssl.SSLContext] = {}
        # For a machine that doesn't say whom it wants to talk to
        self.context = self._make([SETUP_HOST, "*.lgthinq.com", *BROKERS.values()])
        self.context.sni_callback = self._choose
        for region, broker in BROKERS.items():
            for name in (f"{region}-common.lgthinq.com", f"{region}-mclip.lgthinq.com", broker):
                self.prepare(name)
        self.prepare(SETUP_HOST)

    def prepare(self, name: str) -> None:
        """Have a certificate ready for a name."""
        if name not in self._by_name and len(self._by_name) < MOST_NAMES:
            self._by_name[name] = self._make([name])

    def _choose(self, connection: ssl.SSLObject, name: str | None, _context: ssl.SSLContext) -> None:
        name = (name or "").lower()
        self._asked(name)
        if (context := self._by_name.get(name)) is not None:
            connection.context = context

    def _make(self, names: list[str]) -> ssl.SSLContext:
        certificate = (
            _builder(_name(names[0]), self._issuer.subject, self._key.public_key())
            .add_extension(x509.SubjectAlternativeName([x509.DNSName(name) for name in names]), critical=False)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.KeyUsage(True, False, True, False, False, False, False, False, False), critical=True)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(self._ca_key.public_key()), critical=False)
            .sign(self._ca_key, hashes.SHA256())
        )
        failed = self._failed

        class Connection(ssl.SSLObject):
            """asyncio doesn't tell when a TLS connection fails, and that is what one needs to know."""

            def do_handshake(self) -> None:
                try:
                    super().do_handshake()
                except ssl.SSLWantReadError, ssl.SSLWantWriteError:
                    raise  # not over yet
                except ssl.SSLError as err:
                    failed(err.reason or type(err).__name__)
                    raise

        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.sslobject_class = Connection
        context.set_ciphers("DEFAULT:AES128-SHA:AES256-SHA:AES128-SHA256:AES256-SHA256:@SECLEVEL=0")
        context.options &= ~(ssl.OP_NO_TLSv1 | ssl.OP_NO_TLSv1_1)
        context.minimum_version = ssl.TLSVersion.MINIMUM_SUPPORTED
        with tempfile.NamedTemporaryFile() as file:  # only files can be loaded; this one is readable by us alone
            file.write(_pem(certificate).encode() + _key_pem(self._key))
            file.flush()
            os.fsync(file.fileno())
            context.load_cert_chain(file.name)
        return context


def _load(authority: Authority) -> tuple[x509.Certificate, rsa.RSAPrivateKey]:
    key = serialization.load_pem_private_key(authority["key"].encode(), password=None)
    assert isinstance(key, rsa.RSAPrivateKey)
    return x509.load_pem_x509_certificate(authority["certificate"].encode()), key


def _builder(subject: x509.Name, issuer: x509.Name, key: object) -> x509.CertificateBuilder:
    now = datetime.now(UTC)
    return (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key)  # type: ignore[arg-type]
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - BACKDATE)
        .not_valid_after(now + LIFE)
    )


def _name(text: str) -> x509.Name:
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, text)])


def _pem(certificate: x509.Certificate) -> str:
    return certificate.public_bytes(serialization.Encoding.PEM).decode()


def _key_pem(key: rsa.RSAPrivateKey) -> bytes:
    return key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL, serialization.NoEncryption()
    )
