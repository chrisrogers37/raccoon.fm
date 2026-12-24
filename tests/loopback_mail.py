"""A private TLS SMTP receiver recording the boundary between submission and acceptance."""

import ssl
import subprocess
from contextlib import contextmanager
from email import policy
from email.parser import BytesParser
from socketserver import StreamRequestHandler, ThreadingTCPServer
from threading import Thread


class _MailServer(ThreadingTCPServer):
    allow_reuse_address = True


class _Receiver(StreamRequestHandler):
    def handle(self):
        sink = self.server
        self.connection.settimeout(10)
        self.wfile.write(b"220 localhost ESMTP\r\n")
        recipient = None
        while line := self.rfile.readline(8192):
            verb = line.split(maxsplit=1)[0].upper()
            if verb in (b"EHLO", b"HELO", b"MAIL"):
                self.wfile.write(b"250 localhost\r\n")
            elif verb == b"RCPT":
                recipient = line.strip().partition(b":")[2].strip(b"<>").decode("ascii")
                if sink.behavior == "refuse_recipient_permanently":
                    self.wfile.write(b"550 Unknown recipient\r\n")
                else:
                    self.wfile.write(b"250 OK\r\n")
            elif verb == b"DATA":
                sink.submissions += 1
                if sink.behavior == "refuse":
                    self.wfile.write(b"451 Please try later\r\n")
                    continue
                self.wfile.write(b"354 End with a dot\r\n")
                message = bytearray()
                while body := self.rfile.readline(8192):
                    if body == b".\r\n":
                        break
                    message.extend(body[1:] if body.startswith(b"..") else body)
                else:
                    return
                if sink.behavior == "refuse_data_permanently":
                    self.wfile.write(b"550 Message refused\r\n")
                    continue
                if sink.behavior == "disconnect_before_acceptance":
                    return
                sink.messages.append((recipient, BytesParser(policy=policy.default).parsebytes(bytes(message))))
                if sink.behavior == "disconnect_after_acceptance":
                    return
                self.wfile.write(b"250 Accepted\r\n")
            elif verb == b"QUIT":
                self.wfile.write(b"221 Closing\r\n")
                return
            else:
                self.wfile.write(b"250 OK\r\n")  # RSET after a refusal


def create_local_identity(tmp_path):
    key, cert = tmp_path / "mail-key.pem", tmp_path / "mail-cert.pem"
    subprocess.run([
        "openssl", "req", "-x509", "-nodes", "-newkey", "rsa:2048", "-days", "1", "-subj", "/CN=localhost",
        "-addext", "subjectAltName=IP:127.0.0.1", "-addext", "basicConstraints=critical,CA:TRUE",
        "-addext", "keyUsage=critical,digitalSignature,keyEncipherment,keyCertSign",
        "-keyout", str(key), "-out", str(cert),
    ], check=True, capture_output=True, timeout=15)
    return cert, key


@contextmanager
def listen_mail(cert, key, *, port=0):
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.minimum_version = ssl.TLSVersion.TLSv1_2
    tls.load_cert_chain(cert, key)
    with _MailServer(("127.0.0.1", port), _Receiver) as sink:
        sink.socket = tls.wrap_socket(sink.socket, server_side=True)
        sink.messages, sink.submissions, sink.behavior = [], 0, "accept"
        sink.config = dict(EMAIL_TRANSPORT_BACKEND="smtp", EMAIL_FROM="activity@example.test",
                           EMAIL_SMTP_HOST="127.0.0.1", EMAIL_SMTP_PORT=sink.server_address[1])
        thread = Thread(target=sink.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        try:
            yield sink
        finally:
            sink.shutdown()
            thread.join(timeout=10)


@contextmanager
def loopback_mail(tmp_path, monkeypatch):
    cert, key = create_local_identity(tmp_path)
    monkeypatch.setenv("SSL_CERT_FILE", str(cert))
    with listen_mail(cert, key) as sink:
        yield sink
