"""Prefix snapshots and physically isolated Docker executors (no host shell tools)."""
from __future__ import annotations

from contextlib import contextmanager
import json
import subprocess
import threading
import time
import uuid
from pathlib import Path

from .builder import chapter_text, load_book, write_bundles
from .paths import PROJECT_ROOT, SECRETS, digest, inside, read_json, reject_secrets, temporary_directory, writable, write_json, write_text
from .schema import Sample

DEFAULT_IMAGE = "novelplotbench-judge:latest"
SHELL_TOOL = [{"type": "function", "name": "shell_exec", "description": "在只读前文沙盒中检索/读取文件，无网络。",
               "parameters": {"type": "object", "properties": {"command": {"type": "string"}},
                              "required": ["command"], "additionalProperties": False}}]


@contextmanager
def prefix_workspace(data_dir: Path, sample: Sample, *, summaries: bool = False):
    """Never pass books/<id> itself to Docker. Only newly staged files 1..N exist."""
    meta = load_book(data_dir, sample.book_id)
    if (sample.K, sample.genre, sample.split) != (meta.K, meta.genre, meta.split):
        raise ValueError("Sample/book mismatch")
    runtime = writable(PROJECT_ROOT / ".runtime")
    runtime.mkdir(exist_ok=True)
    with temporary_directory(runtime, prefix="prefix_") as temp:
        folder = Path(temp)
        for n in range(1, sample.N + 1):
            write_text(folder / "chapters" / f"{n:04d}.md", chapter_text(data_dir, meta, n))
        write_json(folder / "meta.json", {"sample_id": sample.sample_id, "N": sample.N,
                   "book": meta.book, "author": meta.author})
        if summaries:
            records = []
            for n in range(1, sample.N + 1):
                path = inside(data_dir, data_dir / "books" / sample.book_id / "summaries" / "records" / f"{n:04d}.json")
                rec = read_json(path)
                if rec.get("chapter_number") != n or rec.get("source_sha256") != meta.chapter_sha256[n - 1] or not isinstance(rec.get("summary"), str) or not rec["summary"].strip():
                    raise ValueError("Summary prefix missing, stale, or invalid")
                records.append(rec)
            write_bundles(folder / "summaries", records)
        yield folder


def workspace_hash(folder: Path) -> str:
    return digest("\n".join(p.relative_to(folder).as_posix() + ":" + digest(p.read_text(encoding="utf-8"))
                            for p in sorted(folder.rglob("*")) if p.is_file()))


def _mount(source: Path, target: str, *, readonly: bool = True) -> list[str]:
    source = writable(source)
    if "," in str(source):
        raise ValueError("Docker --mount source cannot contain commas")
    return ["--mount", f"type=bind,source={source.as_posix()},target={target}" + (",readonly" if readonly else "")]


def _base(name: str) -> list[str]:
    return ["docker", "run", "--rm", "--name", name, "--read-only", "--cap-drop=ALL",
            "--security-opt=no-new-privileges", "--memory=1024m", "--cpus=1", "--pids-limit=128",
            "--tmpfs", "/tmp:rw,nosuid,nodev,size=128m", "-w", "/workspace"]


def _stop(name: str) -> None:
    try:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        pass


def bounded_output(command: list[str], *, timeout: int, stop, max_bytes: int = 131072) -> tuple[int, str]:
    """Bound host memory while draining Docker stdout; kill container on overflow."""
    proc = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    buffer = bytearray()
    overflow = threading.Event()
    def read_output():
        try:
            while True:
                chunk = proc.stdout.read(4096)
                if not chunk:
                    break
                remaining = max_bytes - len(buffer)
                buffer.extend(chunk[:remaining])
                if len(chunk) > remaining:
                    overflow.set()
                    break
        finally:
            proc.stdout.close()
    reader = threading.Thread(target=read_output, daemon=True)
    reader.start()
    deadline = time.monotonic() + timeout
    try:
        while proc.poll() is None:
            if overflow.is_set():
                raise RuntimeError("Sandbox output limit exceeded; container destroyed")
            if time.monotonic() >= deadline:
                raise RuntimeError("Sandbox command timed out; container destroyed")
            try:
                proc.wait(timeout=0.1)
            except subprocess.TimeoutExpired:
                pass
        reader.join(timeout=2)
        if reader.is_alive() or overflow.is_set():
            raise RuntimeError("Sandbox output limit exceeded or pipe remained open; container destroyed")
        return proc.returncode, buffer.decode("utf-8", errors="replace")
    except BaseException:
        stop()
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=10)
        reader.join(timeout=2)
        raise


class ReadOnlySandbox:
    """Network-less shell container. API credentials stay in the host process."""
    def __init__(self, workspace: Path, image: str = DEFAULT_IMAGE):
        self.workspace, self.image = workspace, image
        self.name = "npb_shell_" + uuid.uuid4().hex[:12]
        self.commands = 0

    def start_command(self) -> list[str]:
        return (_base(self.name) + ["--network=none", "-d"] + _mount(self.workspace, "/workspace")
                + [self.image, "python3", "-c", "import time; time.sleep(3600)"])

    def __enter__(self):
        try:
            proc = subprocess.run(self.start_command(), capture_output=True, timeout=120)
            if proc.returncode:
                raise RuntimeError("Docker sandbox startup failed; check Docker Desktop/image")
        except BaseException:
            _stop(self.name)
            raise
        return self

    def exec(self, command: str) -> str:
        if not isinstance(command, str) or not command.strip() or len(command) > 12000:
            raise ValueError("Invalid shell command")
        self.commands += 1
        rc, raw = bounded_output(["docker", "exec", self.name, "sh", "-lc", command],
                                 timeout=25, stop=lambda: _stop(self.name))
        output = raw[:20000]
        reject_secrets(output)
        return json.dumps({"returncode": rc, "output": output, "truncated": len(raw) > 20000}, ensure_ascii=False)

    def __exit__(self, *_):
        _stop(self.name)


def codex_command(workspace: Path, auth_dir: Path, out_dir: Path, name: str,
                  model: str, effort: str, image: str = DEFAULT_IMAGE) -> list[str]:
    return (_base(name) + ["-i", "-e", "CODEX_HOME=/codex_home"]
            + _mount(workspace, "/workspace") + _mount(auth_dir, "/codex_home", readonly=False)
            + _mount(out_dir, "/out", readonly=False)
            + [image, "codex", "exec", "--dangerously-bypass-approvals-and-sandbox", "--ignore-user-config",
               "--ephemeral", "--skip-git-repo-check", "-m", model, "-c", f'model_reasoning_effort="{effort}"',
               "-C", "/workspace", "-o", "/out/last_message.txt", "-"])


def run_codex(workspace: Path, prompt: str, *, model: str = "gpt-6-astra", effort: str = "high",
              image: str = DEFAULT_IMAGE, timeout: int = 600) -> str:
    auth_source = Path.home() / ".codex/auth.json"
    auth = read_json(auth_source)
    # A subscription session is required: do not silently bill an API key.
    if auth.get("OPENAI_API_KEY") or not auth.get("tokens", {}).get("access_token"):
        raise ValueError("codex-docker requires a Codex subscription login, without an API key")
    for value in auth["tokens"].values():
        if isinstance(value, str) and value:
            SECRETS.add(value)
    runtime = writable(PROJECT_ROOT / ".runtime")
    runtime.mkdir(exist_ok=True)
    name = "npb_codex_" + uuid.uuid4().hex[:12]
    with temporary_directory(runtime, prefix="codex_") as temp:
        auth_dir, out_dir = Path(temp) / "auth", Path(temp) / "out"
        auth_dir.mkdir()
        out_dir.mkdir()
        # Only auth.json; no host config, AGENTS, plugins, history, or workspace.
        credential_copy = {"auth_mode": "chatgpt", "tokens": auth["tokens"]}
        if "last_refresh" in auth:
            credential_copy["last_refresh"] = auth["last_refresh"]
        # Intentionally bypass general output writers ONLY for this disposable auth
        # file: their secret guard correctly forbids credentials in normal artifacts.
        writable(auth_dir / "auth.json").write_text(json.dumps(credential_copy), encoding="utf-8")
        try:
            proc = subprocess.run(codex_command(workspace, auth_dir, out_dir, name, model, effort, image),
                                  input=prompt, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, text=True, encoding="utf-8",
                                  errors="replace", timeout=timeout)
            if proc.returncode:
                raise RuntimeError("codex-docker judge failed; diagnostics suppressed to protect credentials")
            path = out_dir / "last_message.txt"
            if not path.is_file() or path.stat().st_size > 262144:
                raise ValueError("Codex returned no final message")
            text = path.read_text(encoding="utf-8").strip()
            reject_secrets(text)
            return text
        finally:
            _stop(name)
