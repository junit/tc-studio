from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import socket
import ssl
import threading

import httpx2
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from core.extensions.network import GuardedTransport, NetworkPolicy, NetworkPolicyError, origin
from core.extensions.store import ExtensionConflict


def addresses(*values):
    return [(socket.AF_INET6 if ":" in value else socket.AF_INET, socket.SOCK_STREAM, 6, "", (value, 443)) for value in values]


@pytest.mark.asyncio
async def test_request_guard_rechecks_revocation_after_dns_before_any_header_is_sent(monkeypatch):
    revoked, sent = [], []
    async def resolve(*args, **kwargs):
        revoked.append(True)
        return addresses("8.8.8.8")
    class Transport(httpx2.AsyncBaseTransport):
        def __init__(self, **kwargs):
            pass
        async def handle_async_request(self, request):
            sent.append(request)
            return httpx2.Response(200)
    def current():
        if revoked:
            raise ExtensionConflict("synthetic revoked during DNS")
    monkeypatch.setattr("anyio.getaddrinfo", resolve)
    monkeypatch.setattr(httpx2, "AsyncHTTPTransport", Transport)
    async with httpx2.AsyncClient(transport=GuardedTransport(NetworkPolicy(approved_origins=[]), resource_url="https://synthetic.example/a", request_guard=current)) as client:
        with pytest.raises(ExtensionConflict):
            await client.get("https://synthetic.example/a", headers={"Authorization": "synthetic"})
    assert not sent


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["127.0.0.1", "10.0.0.1", "169.254.169.254", "100.100.100.200", "::1", "::ffff:127.0.0.1", "64:ff9b::a00:1", "0.0.0.0", "224.0.0.1"])
async def test_private_mapped_metadata_and_tunnel_addresses_are_denied(monkeypatch, value):
    async def resolve(*args, **kwargs):
        return addresses("8.8.8.8", value)
    monkeypatch.setattr("anyio.getaddrinfo", resolve)
    with pytest.raises(ValueError):
        await NetworkPolicy(approved_origins=[]).resolve("https://synthetic.example/mcp")


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [
    "169.254.169.254", "100.100.100.200",
    "::ffff:169.254.169.254", "::ffff:a9fe:a9fe",
    "::ffff:100.100.100.200", "::ffff:6464:64c8",
    "168.63.129.16", "::ffff:a83f:8110", "fd00:ec2::254",
    "64:ff9b::a9fe:a9fe", "64:ff9b:1::a9fe:a9fe",
])
async def test_approved_origin_cannot_reach_metadata_through_ipv4_mapping(monkeypatch, value):
    async def resolve(*args, **kwargs):
        return addresses("8.8.8.8", value)
    monkeypatch.setattr("anyio.getaddrinfo", resolve)
    with pytest.raises(NetworkPolicyError):
        await NetworkPolicy(approved_origins=["https://synthetic.example"]).resolve("https://synthetic.example/mcp")


@pytest.mark.asyncio
@pytest.mark.parametrize(("target", "address", "allowed"), [
    ("https://synthetic.example/mcp", "198.18.0.42", True),
    ("https://sub.synthetic.example/mcp", "198.18.0.42", False),
    ("https://synthetic.example:444/mcp", "198.18.0.42", False),
    ("http://synthetic.example/mcp", "198.18.0.42", False),
    ("https://other.example/mcp", "8.8.8.8", True),
])
async def test_private_origin_exception_is_exact_without_restricting_public_https(monkeypatch, target, address, allowed):
    async def resolve(*args, **kwargs):
        return addresses(address)
    monkeypatch.setattr("anyio.getaddrinfo", resolve)
    policy = NetworkPolicy(approved_origins=["https://synthetic.example"])
    if allowed:
        _, resolved = await policy.resolve(target)
        assert resolved == address
    else:
        with pytest.raises(NetworkPolicyError):
            await policy.resolve(target)


@pytest.mark.asyncio
async def test_rebinding_revalidated_and_transport_pins_host_and_sni(monkeypatch):
    resolved, sent, options = [], [], []

    async def resolve(*args, **kwargs):
        resolved.append(True)
        return addresses("8.8.8.8" if len(resolved) == 1 else "127.0.0.1")

    class Transport(httpx2.AsyncBaseTransport):
        def __init__(self, **kwargs):
            options.append(kwargs)

        async def handle_async_request(self, request):
            sent.append(request)
            return httpx2.Response(200, content=b"ok")

    monkeypatch.setattr("anyio.getaddrinfo", resolve)
    monkeypatch.setattr(httpx2, "AsyncHTTPTransport", Transport)
    async with httpx2.AsyncClient(transport=GuardedTransport(NetworkPolicy(approved_origins=[]), resource_url="https://synthetic.example:80/mcp")) as client:
        assert (await client.get("https://synthetic.example:80/mcp")).text == "ok"
        with pytest.raises(ValueError):
            await client.get("https://synthetic.example:80/mcp")
    assert len(sent) == 1 and sent[0].url.host == "8.8.8.8"
    assert sent[0].headers["Host"] == "synthetic.example:80"
    assert sent[0].extensions["sni_hostname"] == "synthetic.example"
    assert options[0]["trust_env"] is False and options[0]["retries"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["cross-origin-secret", "compressed", "large"])
async def test_response_bombs_and_cross_origin_credentials_are_denied(monkeypatch, case):
    async def resolve(*args, **kwargs):
        return addresses("8.8.8.8")

    class Transport(httpx2.AsyncBaseTransport):
        def __init__(self, **kwargs):
            pass

        async def handle_async_request(self, request):
            assert case != "cross-origin-secret", "secret reached the network"
            return httpx2.Response(200, headers={"Content-Encoding": "gzip"} if case == "compressed" else {}, content=b"x" * 33)

    monkeypatch.setattr("anyio.getaddrinfo", resolve)
    monkeypatch.setattr(httpx2, "AsyncHTTPTransport", Transport)
    async with httpx2.AsyncClient(transport=GuardedTransport(NetworkPolicy(approved_origins=[]), resource_url="https://synthetic.example/mcp", secret_headers={"X-Secret"}, max_response_bytes=32)) as client:
        with pytest.raises(ValueError):
            await client.get("https://other.example/mcp", headers={"X-Secret": "synthetic-value"})


def certificates(tmp_path):
    now = datetime.now(timezone.utc)
    authority = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "TC synthetic CA")])
    ca = (x509.CertificateBuilder().subject_name(ca_name).issuer_name(ca_name).public_key(authority.public_key())
          .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(minutes=1)).not_valid_after(now + timedelta(days=1))
          .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
          .add_extension(x509.SubjectKeyIdentifier.from_public_key(authority.public_key()), critical=False)
          .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(authority.public_key()), critical=False)
          .add_extension(x509.KeyUsage(digital_signature=False, content_commitment=False, key_encipherment=False, data_encipherment=False,
                                      key_agreement=False, key_cert_sign=True, crl_sign=True, encipher_only=None, decipher_only=None), critical=True)
          .sign(authority, hashes.SHA256()))
    paths = {}
    ca_path = tmp_path / "ca.pem"
    ca_path.write_bytes(ca.public_bytes(serialization.Encoding.PEM))
    paths["ca"] = str(ca_path)
    for role in ("server", "client"):
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost" if role == "server" else "synthetic client")])
        builder = (x509.CertificateBuilder().subject_name(name).issuer_name(ca_name).public_key(key.public_key())
                   .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(minutes=1)).not_valid_after(now + timedelta(days=1))
                   .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
                   .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
                   .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(authority.public_key()), critical=False)
                   .add_extension(x509.KeyUsage(digital_signature=True, content_commitment=False, key_encipherment=True, data_encipherment=False,
                                              key_agreement=False, key_cert_sign=False, crl_sign=False, encipher_only=None, decipher_only=None), critical=True)
                   .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH if role == "server" else ExtendedKeyUsageOID.CLIENT_AUTH]), critical=False))
        if role == "server":
            builder = builder.add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), critical=False)
        certificate = builder.sign(authority, hashes.SHA256())
        for label, data in ((role + "_cert", certificate.public_bytes(serialization.Encoding.PEM)),
                            (role + "_key", key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))):
            path = tmp_path / (label + ".pem")
            path.write_bytes(data)
            paths[label] = str(path)
    return paths


@pytest.mark.asyncio
async def test_real_tls_uses_deployment_ca_client_certificate_and_original_sni(tmp_path, monkeypatch):
    files = certificates(tmp_path)
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(self.connection.getpeercert())
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(files["server_cert"], files["server_key"])
    context.load_verify_locations(files["ca"])
    context.verify_mode = ssl.CERT_REQUIRED
    server.socket = context.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        monkeypatch.setenv("TC_STUDIO_EXTENSION_CA_FILE", files["ca"])
        monkeypatch.setenv("TC_STUDIO_EXTENSION_CLIENT_CERT", files["client_cert"])
        monkeypatch.setenv("TC_STUDIO_EXTENSION_CLIENT_KEY", files["client_key"])
        url = f"https://localhost:{server.server_port}/mcp"
        async with httpx2.AsyncClient(transport=GuardedTransport(NetworkPolicy(approved_origins=[url]), resource_url=url), timeout=3) as client:
            assert (await client.get(url)).text == "ok"
        assert seen and seen[0]["subject"] == ((('commonName', 'synthetic client'),),)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(3)


@pytest.mark.asyncio
async def test_real_explicit_proxy_receives_only_validated_pinned_destination(monkeypatch):
    seen = []

    class Proxy(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append((self.path, self.headers["Host"]))
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Proxy)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        monkeypatch.setenv("TC_STUDIO_EXTENSION_PROXY_URL", f"http://127.0.0.1:{server.server_port}")
        url = "http://localhost:18999/mcp"
        async with httpx2.AsyncClient(transport=GuardedTransport(NetworkPolicy(approved_origins=[url]), resource_url=url), timeout=3) as client:
            assert (await client.get(url)).text == "ok"
            with pytest.raises(ValueError):
                await client.get("http://localhost:19000/mcp")
        assert len(seen) == 1 and seen[0][1] == "localhost:18999"
        assert "localhost" not in seen[0][0] and ":18999/mcp" in seen[0][0]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(3)


@pytest.mark.parametrize("url", ["https://user:pass@host/mcp", "https://host:0/mcp", "https://./mcp", "https://host/mcp#fragment", "https://host\\@evil/mcp"])
def test_invalid_origin_syntax(url):
    with pytest.raises(ValueError):
        origin(url)
