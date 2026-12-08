import os, socket
from pathlib import Path

class ScanUnavailable(RuntimeError):
    pass

def scan_file(path: Path) -> tuple[str, str]:
    host = os.getenv("CLAMAV_HOST", "127.0.0.1")
    port = int(os.getenv("CLAMAV_PORT", "3310"))
    timeout = int(os.getenv("CLAMAV_TIMEOUT", "600"))
    # ClamAV INSTREAM protocol; send file bytes in bounded blocks.
    try:
        with socket.create_connection((host, port), timeout=10) as sock:
            sock.settimeout(timeout)
            sock.sendall(b"zINSTREAM\0")
            with path.open("rb") as f:
                while True:
                    block = f.read(1024 * 1024)
                    if not block:
                        break
                    sock.sendall(len(block).to_bytes(4, "big") + block)
            sock.sendall((0).to_bytes(4, "big"))
            chunks = []
            while True:
                data = sock.recv(4096)
                if not data:
                    break
                chunks.append(data)
                if b"\0" in data:
                    break
        response = b"".join(chunks).decode("utf-8", "replace").strip("\0\r\n ")
        if response.endswith("OK"):
            return "clean", response
        if "FOUND" in response:
            return "infected", response
        raise ScanUnavailable(f"Unexpected ClamAV response: {response[:500]}")
    except (OSError, TimeoutError) as exc:
        raise ScanUnavailable(str(exc)) from exc
