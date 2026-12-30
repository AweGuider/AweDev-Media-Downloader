import ctypes
import multiprocessing
import os
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from dataclasses import replace
from pathlib import Path

from .errors import DownloadCancelled
from .files import unique_destination_directory, unique_destination_path


def _transfer(bundle, options, report):
    from downloader import make_progress_hook, media_service

    cancel = threading.Event()
    return media_service.download(bundle, options, cancel, make_progress_hook(cancel, report))


def _worker(pipe, scratch, transfer, bundle, options):
    with pipe:
        if os.name != "nt":
            os.setsid()
        # Do not let a provider launch subprocesses before the parent owns the tree.
        pipe.recv()
        tempfile.tempdir = str(scratch)
        os.environ.update(TEMP=str(scratch), TMP=str(scratch), TMPDIR=str(scratch))
        try:
            result = transfer(bundle, options, lambda text: pipe.send(("progress", text)))
            pipe.send(("done", result))
        except DownloadCancelled as exc:
            pipe.send(("cancelled", str(exc)))
        except Exception as exc:
            pipe.send(("error", str(exc) or type(exc).__name__))


def _windows_job(process):
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.restype = ctypes.c_void_p
    job = ctypes.c_void_p(kernel.CreateJobObjectW(None, None))
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    if not kernel.AssignProcessToJobObject(job, ctypes.c_void_p(process.sentinel)):
        error = ctypes.WinError(ctypes.get_last_error())
        kernel.CloseHandle(job)
        raise error
    return kernel, job


def _supervise(scratch, bundle, options, cancel, report):
    context = multiprocessing.get_context("spawn")
    parent, child = context.Pipe()
    with parent, child:
        process = context.Process(target=_worker, args=(child, scratch, _transfer, bundle, options))
        process.start()
        child.close()
        job = None
        try:
            if os.name == "nt":
                kernel, job = _windows_job(process)
            parent.send(True)
            while not cancel.is_set():
                if not parent.poll(.05):
                    continue
                kind, value = parent.recv()
                if kind == "done":
                    process.join(timeout=.5)
                    return value
                if kind == "cancelled":
                    raise DownloadCancelled(value)
                if kind == "error":
                    raise RuntimeError(value)
                report(value)
            raise DownloadCancelled("Download cancelled")
        except (EOFError, BrokenPipeError) as error:
            raise RuntimeError("The download worker stopped unexpectedly.") from error
        finally:
            # Even a failed worker can leave a running FFmpeg or JS runtime behind.
            try:
                if job:
                    if not kernel.TerminateJobObject(job, 1):
                        raise ctypes.WinError(ctypes.get_last_error())
                elif os.name != "nt" and process.exitcode is None:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
            finally:
                if job:
                    kernel.CloseHandle(job)
                process.join(timeout=.2)
                if process.is_alive():
                    process.kill()
                    process.join()
                process.close()


def _remove(directory):
    # Windows may briefly retain file handles while a terminated process exits.
    for attempt in range(21):
        try:
            shutil.rmtree(directory)
            return
        except OSError:
            if attempt == 20:
                raise
            time.sleep(.05)


def isolated_download(bundle, options, cancel, report):
    output = options.output_directory
    output.mkdir(parents=True, exist_ok=True)
    scratch = Path(tempfile.mkdtemp(prefix="awedev-job-"))
    ready = None
    keep_temp = False
    try:
        # Stage cross-volume copies on the target drive so publication is a rename.
        ready = Path(tempfile.mkdtemp(prefix=".awedev-", dir=output))
        result = _supervise(scratch, bundle, replace(options, output_directory=ready), cancel, report)
        if cancel.is_set():
            raise DownloadCancelled("Download cancelled")

        paths = result.files + result.transcript_sources
        folder = paths[0].parent
        if (folder != ready and folder.parent != ready) or any(p.parent != folder for p in paths):
            raise RuntimeError("Unexpected download location.")
        if folder != ready:
            destination = unique_destination_directory(output, folder.name)
            folder.rename(destination)
            published = {p: destination / p.name for p in paths}
        else:
            published = {p: p.rename(unique_destination_path(output, p.name)) for p in paths}
        keep_temp = not options.cleanup_enabled
        return replace(result, files=tuple(published[p] for p in result.files),
                       transcript_sources=tuple(published[p] for p in result.transcript_sources))
    finally:
        try:
            if ready:
                _remove(ready)
        finally:
            if not keep_temp or not any(scratch.iterdir()):
                _remove(scratch)


def run_component(worker_path, request_path, cancel_event, cancelled_error):
    # Keep frames, audio and model output inside the parent's request directory.
    scratch = str(request_path.parent)
    with subprocess.Popen(
        [str(worker_path), "--request", str(request_path)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        env=dict(os.environ, TEMP=scratch, TMP=scratch, TMPDIR=scratch),
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        start_new_session=os.name != "nt",
    ) as process:
        while True:
            try:
                stdout, stderr = process.communicate(timeout=.1)
                return process.returncode, stdout, stderr
            except subprocess.TimeoutExpired:
                if cancel_event is None or not cancel_event.is_set():
                    continue
                if os.name == "nt":
                    subprocess.run(
                        ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                        capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW,
                    )
                else:
                    os.killpg(process.pid, signal.SIGKILL)
                if process.poll() is None:
                    process.kill()
                raise cancelled_error("Download cancelled")
