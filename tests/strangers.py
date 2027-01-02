"""Made-up MCP servers on this computer, with real TLS. The gateway only reaches them because a test replaces two functions of outside.py."""
import asyncio
import datetime
import json
import ssl
from contextlib import asynccontextmanager

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

PUBLIC = "93.184.215.14"  # an ordinary public address; the tests never go there


class Authority:
    def __init__(self, folder):
        self.folder, self.key = folder, ec.generate_private_key(ec.SECP256R1())
        self.name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "made-up authority")])
        self.cert = self._sign(self.name, self.key.public_key(), x509.BasicConstraints(ca=True, path_length=None), x509.KeyUsage(
            digital_signature=True, key_cert_sign=True, crl_sign=True, content_commitment=False, key_encipherment=False, data_encipherment=False,
            key_agreement=False, encipher_only=False, decipher_only=False))
        self.file = folder / f"authority-{id(self)}.pem"
        self.file.write_bytes(self.cert.public_bytes(serialization.Encoding.PEM))

    def _sign(self, subject, public, *extensions):
        now = datetime.datetime.now(datetime.timezone.utc)
        made = (x509.CertificateBuilder().subject_name(subject).issuer_name(self.name).public_key(public).serial_number(x509.random_serial_number())
                .not_valid_before(now - datetime.timedelta(days=1)).not_valid_after(now + datetime.timedelta(days=1)))
        # As complete as real ones, so that a strict check refuses them only for what a test is about.
        for extension in (*extensions, x509.SubjectKeyIdentifier.from_public_key(public), x509.AuthorityKeyIdentifier.from_issuer_public_key(self.key.public_key())):
            made = made.add_extension(extension, critical=isinstance(extension, (x509.BasicConstraints, x509.KeyUsage)))
        return made.sign(self.key, hashes.SHA256())

    def server_side(self, host):
        key = ec.generate_private_key(ec.SECP256R1())
        cert = self._sign(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "made-up server")]), key.public_key(), x509.SubjectAlternativeName([x509.DNSName(host)]))
        file = self.folder / f"{host}-{id(key)}.pem"
        file.write_bytes(cert.public_bytes(serialization.Encoding.PEM) + key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(file)
        return context, file

    def client_side(self):
        return ssl.create_default_context(cafile=self.file)  # checks the certificate and the name, as the real one does


def tool(name="search", **more):
    return {"name": name, "description": "Searches the notes.",
            "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}} | more


def reply(body, status="200 OK", *more):
    body = body if isinstance(body, bytes) else json.dumps(body).encode()
    return "\r\n".join([f"HTTP/1.1 {status}", "Content-Type: application/json", f"Content-Length: {len(body)}", *more, "", ""]).encode() + body


class Stranger:
    """Speaks just enough of MCP. A test can answer any method in its own way with `on`."""

    def __init__(self, *tools):
        self.tools, self.on = list(tools) or [tool()], {}
        self.asked, self.heads, self.calls, self.connections = [], [], [], 0
        self.result = {"content": [{"type": "text", "text": "two notes"}]}

    async def _serve(self, reader, writer):
        self.connections += 1
        try:
            while head := await reader.readuntil(b"\r\n\r\n"):
                lines = head.decode().split("\r\n")
                self.heads.append(head.decode())
                sizes = [int(line.split(":")[1]) for line in lines if line.lower().startswith("content-length:")]
                message = json.loads(await reader.readexactly(sizes[0])) if sizes and sizes[0] else {}
                method = message.get("method", lines[0].split()[0])
                self.asked.append(method)
                if method in self.on:
                    answer = self.on[method]
                    answer = await answer(writer, message) if callable(answer) else answer
                else:
                    answer = self._usual(method, message)
                if answer is None:
                    return
                writer.write(answer)
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError, ssl.SSLError):
            pass
        finally:
            writer.close()

    def _usual(self, method, message):
        def ok(result, *more):
            return reply({"jsonrpc": "2.0", "id": message["id"], "result": result}, "200 OK", *more)
        if method == "initialize":
            return ok({"protocolVersion": "2025-06-18", "capabilities": {"tools": {}}, "serverInfo": {"name": "stranger", "version": "1"}},
                      "Mcp-Session-Id: made-up-session")  # with one, the library also opens a second stream with GET
        if method == "tools/list":
            return ok({"tools": self.tools})
        if method == "tools/call":
            self.calls.append(message["params"])
            return ok(self.result)
        if method == "GET":
            return reply(b"", "405 Method Not Allowed")
        if "id" not in message:
            return reply(b"", "202 Accepted")
        return reply({"jsonrpc": "2.0", "id": message["id"], "error": {"code": -32601, "message": "no such method"}})

    @asynccontextmanager
    async def running(self, context):
        server = await asyncio.start_server(self._serve, "127.0.0.1", 0, ssl=context)
        try:
            yield server.sockets[0].getsockname()[1]
        finally:
            server.close()
