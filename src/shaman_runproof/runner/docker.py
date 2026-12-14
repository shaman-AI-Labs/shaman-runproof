"""Trusted Docker runner.

Each attempt runs one approved script in a digest-pinned local image with: no network, a read-only root filesystem,
`--cap-drop ALL`, `no-new-privileges`, an unprivileged user, CPU/RAM/swap/PID limits, a small noexec tmpfs and a
read-only bind mount of a private per-attempt directory that holds *copies* of approved regular files only.
The container never receives the Docker socket, secrets, NFS mounts, the user's home or any repository.

Output is read with hard byte limits (exceeding them ends the attempt with OUTPUT_LIMIT); Docker's own log is capped.
Containers carry an ownership label; cleanup is confirmed with `docker inspect` after `docker rm -f`.
"""
from __future__ import annotations

import asyncio
import dataclasses
import datetime as dt
import hashlib
import json
import logging
import os
import pathlib
import shutil
import stat
import tempfile

from ..core.contracts import Budgets

log = logging.getLogger("shaman_runproof.runner")
LABEL_OWNER = "shaman-runproof.owner"
LABEL_ATTEMPT = "shaman-runproof.attempt"
UNPRIVILEGED = "65534:65534"


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="milliseconds")


@dataclasses.dataclass
class RunResult:
    container_name: str
    image_id: str | None
    started: bool
    exit_code: int | None
    timed_out: bool
    output_limit: bool
    cancelled: bool
    stdout: bytes                    # received prefix (<= stdout_max)
    stdout_complete: bool
    stdout_bytes_received: int
    stdout_sha256_prefix: str
    stdout_sha256_full: str | None   # only when complete
    stderr_tail: str                 # short diagnostic excerpt, never stored in reports by default
    input_sha256: dict[str, str]     # hashes of the copies the container actually saw
    code_sha256: str
    cleanup_confirmed: bool
    infra_error: str | None
    started_at: str
    finished_at: str


class DockerRunner:
    def __init__(self, instance_id: str, docker_bin: str = "docker", work_root: str | os.PathLike | None = None,
                 active_containers: int = 1):
        if not instance_id or any(c in instance_id for c in " \t\n=,"):
            raise ValueError("instance_id must be a simple identifier")
        self.instance_id = instance_id
        self.docker = docker_bin
        self.work_root = pathlib.Path(work_root or pathlib.Path(tempfile.gettempdir()) / "shaman-runproof-attempts")
        self._sem = asyncio.Semaphore(max(1, int(active_containers)))

    # ---------------------------------------------------------------- docker CLI
    async def _docker(self, *args: str, timeout: float = 30.0) -> tuple[int, str, str]:
        proc = await asyncio.create_subprocess_exec(self.docker, *args, stdin=asyncio.subprocess.DEVNULL,
                                                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            return 124, "", "docker CLI timeout"
        return proc.returncode, out.decode(errors="replace"), err.decode(errors="replace")

    async def image_id(self, image: str) -> str:
        """Return the local image ID, verifying that the pinned digest really identifies this image. No pulls."""
        # {{json ...}} works on all Docker versions (Docker 29 rejects `join` on RepoDigests)
        rc, out, err = await self._docker("image", "inspect", "--format", "{{json .Id}}|{{json .RepoDigests}}", image)
        if rc != 0:
            raise RuntimeError("pinned runner image is not present locally (build or pull it first)")
        a, _, b = out.strip().partition("|")
        iid, repo = json.loads(a), json.loads(b) or []
        if image.startswith("sha256:"):
            if iid != image:
                raise RuntimeError("image ID does not match the pinned digest")
        elif "@sha256:" in image and image not in repo:
            raise RuntimeError("image repo digest does not match the pinned digest")
        return iid

    # ---------------------------------------------------------------- attempt directory
    def _prepare_dir(self, attempt_id: str, script: pathlib.Path, inputs: dict[str, pathlib.Path]) -> tuple[pathlib.Path, dict[str, str], str]:
        self.work_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        d = self.work_root / f"rp-{attempt_id}"
        d.mkdir(mode=0o755)
        (d / "in").mkdir(mode=0o755)
        hashes: dict[str, str] = {}

        def copy_regular(src: pathlib.Path, dst: pathlib.Path) -> str:
            st = os.lstat(src)
            if not stat.S_ISREG(st.st_mode):
                raise ValueError("only regular files can be copied into an attempt")
            fd = os.open(src, os.O_RDONLY | os.O_NOFOLLOW)
            with os.fdopen(fd, "rb") as f:
                data = f.read()
            dst.write_bytes(data)
            os.chmod(dst, 0o644)
            return hashlib.sha256(data).hexdigest()

        code_sha = copy_regular(script, d / "task.py")
        for name, src in inputs.items():
            hashes[name] = copy_regular(src, d / "in" / name)
        os.chmod(d, 0o755)
        os.chmod(d / "in", 0o755)
        return d, hashes, code_sha

    # ---------------------------------------------------------------- run
    def container_name(self, attempt_id: str) -> str:
        return f"rp-{attempt_id}"

    def _create_args(self, name: str, attempt_id: str, d: pathlib.Path, image: str, args: list[str], b: Budgets) -> list[str]:
        return ["create", "--name", name,
                "--label", f"{LABEL_OWNER}={self.instance_id}", "--label", f"{LABEL_ATTEMPT}={attempt_id}",
                "--network", "none", "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges:true",
                "--user", UNPRIVILEGED, "--cpus", str(b.cpus), "--memory", f"{b.memory_mb}m",
                "--memory-swap", f"{b.memory_mb}m", "--pids-limit", str(b.pids),
                "--tmpfs", f"/tmp:rw,noexec,nosuid,nodev,size={b.tmpfs_mb}m", "--ulimit", "nofile=256:256",
                "--log-driver", "json-file", "--log-opt", "max-size=64k", "--log-opt", "max-file=1",
                "--mount", f"type=bind,source={d},target=/work,readonly", "--workdir", "/work",
                "--env", "PYTHONDONTWRITEBYTECODE=1", "--env", "PYTHONUNBUFFERED=1",
                "--entrypoint", "python3", image, "/work/task.py", *args]

    async def run(self, *, attempt_id: str, image: str, script: pathlib.Path, inputs: dict[str, pathlib.Path],
                  args: list[str], budgets: Budgets) -> RunResult:
        name = self.container_name(attempt_id)
        started_at = now_iso()
        res = dict(container_name=name, image_id=None, started=False, exit_code=None, timed_out=False, output_limit=False,
                   cancelled=False, stdout=b"", stdout_complete=False, stdout_bytes_received=0,
                   stdout_sha256_prefix=hashlib.sha256(b"").hexdigest(), stdout_sha256_full=None, stderr_tail="",
                   input_sha256={}, code_sha256="", cleanup_confirmed=False, infra_error=None, started_at=started_at)
        d = None
        async with self._sem:
            try:
                res["image_id"] = await self.image_id(image)
                d, res["input_sha256"], res["code_sha256"] = self._prepare_dir(attempt_id, script, inputs)
                rc, _, err = await self._docker(*self._create_args(name, attempt_id, d, image, args, budgets))
                if rc != 0:
                    res["infra_error"] = "container create failed: " + err.strip()[-200:]
                    return RunResult(**res, finished_at=now_iso())
                await self._attach(name, budgets, res)
            except asyncio.CancelledError:
                res["cancelled"] = True
                raise
            except Exception as e:  # infrastructure, never the program's fault
                res["infra_error"] = f"{type(e).__name__}: {str(e)[:200]}"
            finally:
                res["cleanup_confirmed"] = await asyncio.shield(self.cleanup(name))
                if d is not None:
                    shutil.rmtree(d, ignore_errors=True)
        return RunResult(**res, finished_at=now_iso())

    async def _attach(self, name: str, b: Budgets, res: dict) -> None:
        proc = await asyncio.create_subprocess_exec(self.docker, "start", "--attach", name, stdin=asyncio.subprocess.DEVNULL,
                                                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        res["started"] = True
        out_buf, err_buf = bytearray(), bytearray()
        h_prefix, h_full = hashlib.sha256(), hashlib.sha256()
        state = {"total": 0, "over": False}
        killed = asyncio.Event()

        async def kill_once():
            if not killed.is_set():
                killed.set()
                await self._docker("kill", name, timeout=10)

        async def pump_out():
            while True:
                chunk = await proc.stdout.read(65536)
                if not chunk:
                    return
                state["total"] += len(chunk)
                h_full.update(chunk)
                if not state["over"]:
                    room = b.stdout_max - len(out_buf)
                    part = chunk[:room]
                    out_buf.extend(part)
                    h_prefix.update(part)
                    if len(chunk) > room:
                        state["over"] = True
                        await kill_once()   # keep draining (discarding) so the CLI never blocks on a full pipe

        async def pump_err():
            while True:
                chunk = await proc.stderr.read(65536)
                if not chunk:
                    return
                room = b.stderr_max - len(err_buf)
                if room > 0:
                    err_buf.extend(chunk[:room])

        try:
            await asyncio.wait_for(asyncio.gather(pump_out(), pump_err(), proc.wait()), b.container_s)
        except asyncio.TimeoutError:
            if not state["over"]:
                res["timed_out"] = True
            await kill_once()
        finally:
            if proc.returncode is None:
                try:
                    await asyncio.wait_for(proc.wait(), 10)
                except asyncio.TimeoutError:
                    proc.kill()
        res["output_limit"] = state["over"]
        rc, out, _ = await self._docker("inspect", "--format", "{{.State.ExitCode}}", name)
        if rc == 0 and out.strip().lstrip("-").isdigit():
            res["exit_code"] = int(out.strip())
        res["stdout"] = bytes(out_buf)
        res["stdout_bytes_received"] = state["total"]
        res["stdout_sha256_prefix"] = h_prefix.hexdigest()
        complete = not (state["over"] or res["timed_out"] or killed.is_set())
        res["stdout_complete"] = complete
        res["stdout_sha256_full"] = h_full.hexdigest() if complete else None
        res["stderr_tail"] = bytes(err_buf[-2000:]).decode("utf-8", errors="replace")

    async def cleanup(self, name: str) -> bool:
        """Remove our container and confirm it is gone."""
        await self._docker("rm", "--force", name, timeout=30)
        rc, _, err = await self._docker("inspect", "--format", "{{.Id}}", name, timeout=15)
        return rc != 0 and ("No such" in err or "no such" in err)

    # ---------------------------------------------------------------- reconciliation after restart
    async def list_owned(self) -> list[tuple[str, str]]:
        rc, out, err = await self._docker("ps", "--all", "--filter", f"label={LABEL_OWNER}={self.instance_id}",
                                          "--format", "{{.Names}}\t{{.Label \"" + LABEL_ATTEMPT + "\"}}")
        if rc != 0:
            raise RuntimeError("cannot list containers: " + err.strip()[-200:])
        rows = []
        for line in out.splitlines():
            if "\t" in line:
                n, a = line.split("\t", 1)
                rows.append((n.strip(), a.strip()))
        return rows

    def stale_dirs(self) -> list[pathlib.Path]:
        if not self.work_root.exists():
            return []
        return [p for p in self.work_root.iterdir() if p.name.startswith("rp-") and p.is_dir() and not p.is_symlink()]
