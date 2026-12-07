"""The web page's HTTPS certificate.

Headhunter makes a self-signed certificate the first time it starts, and keeps it beside its
database, in tls/. A browser warns about it once. A certificate from your own CA, or a public
one, can be imported to replace it; it lives in tls/custom/, and removing it brings the
self-signed one back. Either takes effect for new connections straight away.
"""

import shutil
import socket
import ssl
import subprocess
import tempfile
import time
from pathlib import Path

VALID_DAYS = 3650
EXPIRY_WARNING_DAYS = 30


class TlsError(Exception):
    pass


def self_signed_paths(directory: Path) -> tuple[Path, Path]:
    return directory / "cert.pem", directory / "key.pem"


def custom_paths(directory: Path) -> tuple[Path, Path]:
    return directory / "custom" / "cert.pem", directory / "custom" / "key.pem"


def has_custom(directory: Path) -> bool:
    return all(path.is_file() for path in custom_paths(directory))


def active_paths(directory: Path) -> tuple[Path, Path]:
    """The imported certificate if there is one, else the self-signed one."""
    return custom_paths(directory) if has_custom(directory) else self_signed_paths(directory)


def ensure_self_signed(directory: Path, names: list[str]) -> None:
    """Make the self-signed certificate, if there isn't one yet."""
    cert, key = self_signed_paths(directory)
    if cert.is_file() and key.is_file():
        return
    openssl = shutil.which("openssl")
    if openssl is None:
        raise TlsError("openssl isn't installed, so Headhunter can't make its certificate")
    directory.mkdir(parents=True, exist_ok=True)
    directory.chmod(0o700)
    alt = ",".join(f"DNS:{name}" for name in dict.fromkeys(names))
    result = subprocess.run(
        [openssl, "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes",
         "-days", str(VALID_DAYS), "-subj", f"/CN=Headhunter on {socket.gethostname()}",
         "-addext", f"subjectAltName={alt}", "-addext", "basicConstraints=critical,CA:FALSE",
         "-addext", "keyUsage=critical,digitalSignature", "-addext", "extendedKeyUsage=serverAuth",
         "-keyout", str(key), "-out", str(cert)],
        capture_output=True, text=True, timeout=30,
    )
    if result.returncode != 0:
        raise TlsError(f"openssl failed: {result.stderr.strip()}")
    key.chmod(0o600)


def server_context(directory: Path) -> ssl.SSLContext:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(*active_paths(directory))
    return context


def reload(context: ssl.SSLContext, directory: Path) -> None:
    """Use the active certificate for new connections."""
    context.load_cert_chain(*active_paths(directory))


def check_pair(cert: Path, key: Path) -> None:
    """That the key belongs to the certificate, and both load."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    try:
        context.load_cert_chain(cert, key, password=lambda: b"")
    except ssl.SSLError as error:
        reason = str(error).lower()
        if "key values mismatch" in reason:
            raise TlsError("The key doesn't belong to that certificate") from error
        if "bad decrypt" in reason:
            raise TlsError("The key is protected by a passphrase; give Headhunter an unencrypted key") from error
        raise TlsError(f"Couldn't load the certificate and key: {error}") from error


def _name(fields) -> str | None:
    values = {key: value for rdn in fields or () for key, value in rdn}
    return values.get("commonName") or values.get("organizationName")


def inspect(cert: Path) -> dict:
    """Who a certificate is for, who issued it, when it's valid, and which names it covers."""
    # The standard library's only reader for a certificate file is this helper, which its own tests use
    try:
        decoded = ssl._ssl._test_decode_cert(str(cert))
    except AttributeError as error:
        raise TlsError("This version of Python can't read a certificate's details") from error
    except (ssl.SSLError, OSError) as error:
        raise TlsError(f"Couldn't read the certificate: {error}") from error
    return {
        "subject": _name(decoded.get("subject")),
        "issuer": _name(decoded.get("issuer")),
        "self_signed": decoded.get("subject") == decoded.get("issuer"),
        "not_before": ssl.cert_time_to_seconds(decoded["notBefore"]),
        "not_after": ssl.cert_time_to_seconds(decoded["notAfter"]),
        "names": [f"{kind}:{value}" for kind, value in decoded.get("subjectAltName", ())],
    }


def covers(info: dict, name: str) -> bool:
    """Whether a certificate is valid for a host name or address, as a browser judges it."""
    for entry in info["names"]:
        kind, _, value = entry.partition(":")
        if kind == "IP Address" and value.strip() == name:
            return True
        if kind == "DNS":
            value = value.lower()
            if value == name.lower():
                return True
            if value.startswith("*.") and "." in name and name.lower().split(".", 1)[1] == value[2:]:
                return True
    return False


def describe(directory: Path, names: list[str]) -> dict:
    """The certificate in use, for the page: what it is, and which of Headhunter's names it covers."""
    cert, _ = active_paths(directory)
    info = inspect(cert)
    custom = has_custom(directory)
    return {
        "custom": custom,
        **info,
        "covered": [name for name in names if covers(info, name)],
        "warnings": warnings(info, names, custom),
    }


def warnings(info: dict, names: list[str], custom: bool) -> list[str]:
    """Problems with a certificate. Headhunter's own self-signed one is never checked for names:
    browsers ask about it once whatever it covers."""
    found = []
    now = time.time()
    if info["not_before"] > now:
        found.append("It isn't valid yet")
    if info["not_after"] < now:
        found.append("It has expired")
    elif info["not_after"] < now + EXPIRY_WARNING_DAYS * 86400:
        found.append(f"It expires within {EXPIRY_WARNING_DAYS} days")
    if custom and names and not any(covers(info, name) for name in names):
        found.append("It covers none of Headhunter's names or addresses, so browsers will reject it")
    return found


def import_custom(directory: Path, cert_pem: str, key_pem: str, names: list[str]) -> dict:
    """Check a certificate and key, then use them in place of the self-signed certificate.
    Raises TlsError if they don't belong together or can't be used."""
    if "BEGIN CERTIFICATE" not in cert_pem:
        raise TlsError("That isn't a PEM certificate")
    if "PRIVATE KEY" not in key_pem:
        raise TlsError("That isn't a PEM private key")
    with tempfile.TemporaryDirectory() as scratch:
        cert, key = Path(scratch) / "cert.pem", Path(scratch) / "key.pem"
        cert.write_text(cert_pem)
        key.write_text(key_pem)
        key.chmod(0o600)
        check_pair(cert, key)
        info = inspect(cert)
        if info["not_after"] < time.time():
            raise TlsError("That certificate has expired")
        target_cert, target_key = custom_paths(directory)
        target_cert.parent.mkdir(parents=True, exist_ok=True)
        target_cert.parent.chmod(0o700)
        shutil.copyfile(key, target_key)
        target_key.chmod(0o600)
        shutil.copyfile(cert, target_cert)
    return describe(directory, names)


def remove_custom(directory: Path) -> bool:
    """Go back to the self-signed certificate. Returns whether there was an imported one."""
    cert, key = custom_paths(directory)
    removed = cert.exists() or key.exists()
    cert.unlink(missing_ok=True)
    key.unlink(missing_ok=True)
    return removed
