"""Local git repositories, plain and behind a login, for the #108 tests."""

import base64
import os
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                          check=True, capture_output=True, text=True).stdout.strip()


def make_repo(folder: Path, files: dict[str, str | bytes], tag: str = "v1") -> str:
    """A repository with one commit, tagged; returns the commit."""
    folder.mkdir(parents=True)
    git(folder, "init", "-q", "-b", "main")
    git(folder, "config", "core.ignorecase", "false")
    return commit(folder, files, tag)


def commit(folder: Path, files: dict[str, str | bytes], tag: str = "") -> str:
    for name, data in files.items():
        p = folder / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data if isinstance(data, bytes) else data.encode())
    git(folder, "add", "-A")
    git(folder, "commit", "-q", "-m", "x")
    if tag:
        git(folder, "tag", tag)
    return git(folder, "rev-parse", "HEAD")


class GitServer:
    """git over HTTP for the repositories under `root`. With `token`, every
    request needs it as the password, the way GitHub asks for one. With
    `moved_to`, it answers the first request with a redirect to that URL.
    `logins` has the Authorization header of every request that had one."""

    def __init__(self, root: Path, token: str = "", moved_to: str = ""):
        want = "Basic " + base64.b64encode(f"x-access-token:{token}".encode()).decode()
        self.asked: list[bool] = []
        self.logins: list[str] = []
        asked, logins = self.asked, self.logins

        class Handler(BaseHTTPRequestHandler):
            def _serve(self):
                if login := self.headers.get("Authorization"):
                    logins.append(login)
                ok = not token or self.headers.get("Authorization") == want
                asked.append(ok)
                if ok and moved_to:
                    self.send_response(301)
                    self.send_header("Location", moved_to + self.path)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if not ok:
                    self.send_response(401)
                    self.send_header("WWW-Authenticate", 'Basic realm="t"')
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                path, _, query = self.path.partition("?")
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                env = {**os.environ, "GIT_PROJECT_ROOT": str(root), "GIT_HTTP_EXPORT_ALL": "1",
                       "PATH_INFO": path, "QUERY_STRING": query, "REQUEST_METHOD": self.command,
                       "CONTENT_TYPE": self.headers.get("Content-Type") or "",
                       "CONTENT_LENGTH": str(len(body)),
                       "HTTP_CONTENT_ENCODING": self.headers.get("Content-Encoding") or "",
                       "GIT_PROTOCOL": self.headers.get("Git-Protocol") or ""}
                out = subprocess.run(["git", "-c", "uploadpack.allowReachableSHA1InWant=true",
                                      "http-backend"], input=body, capture_output=True, env=env).stdout
                head, _, data = out.partition(b"\r\n\r\n")
                fields = [ln.split(": ", 1) for ln in head.decode().split("\r\n") if ln]
                status = next((int(v.split()[0]) for k, v in fields if k == "Status"), 200)
                self.send_response(status)
                for k, v in fields:
                    if k != "Status":
                        self.send_header(k, v)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = _serve

            def log_message(self, *a):
                pass

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._httpd.server_port}"
        threading.Thread(target=self._httpd.serve_forever, daemon=True).start()

    def close(self):
        self._httpd.shutdown()
        self._httpd.server_close()
