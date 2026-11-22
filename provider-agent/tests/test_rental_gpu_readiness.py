"""Things a real GPU rental needs that the small CPU rental test never exercised.

The first real rental (a small Python image, no card) worked once two bugs were fixed. Auditing the same path for a GPU rental found that a CUDA or
PyTorch image is many gigabytes, so: the download must not be cut off at the 120 seconds every command gets, the server must hear that this computer
is still working on the rental while it downloads (it ends a starting rental it has not heard of for 5 minutes), a rental that asked for no card must
not be given one by an image that says NVIDIA_VISIBLE_DEVICES=all, and making a big workspace readable again must not be cut off either.
"""

from __future__ import annotations

import asyncio
import subprocess
import time
import types

import pytest
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

from computecoin_agent import session_agent as sa
from test_container_rental_agent import IMG, SID, FakeApi, Runner, _beats, _claim, _ex, _run_for, agent_for, run_serve


@pytest.fixture(autouse=True)
def _fast(monkeypatch):
    monkeypatch.setattr(sa, "HEARTBEAT_SECONDS", 0.02)
    monkeypatch.setattr(sa, "HEARTBEAT_RETRY_SECONDS", 0.01)
    real = asyncio.sleep

    async def quick(delay, *a, **k):
        return await real(min(delay, 0.02), *a, **k)

    monkeypatch.setattr(sa.asyncio, "sleep", quick)


class PullRunner(Runner):
    """`docker image inspect` says the image is not here; `docker pull` takes ``pull_seconds`` and then succeeds, fails or times out."""

    def __init__(self, *, present=False, pull_rc=0, pull_timeout=False, pull_seconds=0.0, **kw):
        super().__init__(**kw)
        self.present, self.pull_rc, self.pull_timeout, self.pull_seconds = present, pull_rc, pull_timeout, pull_seconds

    def __call__(self, argv):
        if argv[:3] == ["docker", "image", "inspect"]:
            self.calls.append(list(argv))
            return types.SimpleNamespace(returncode=0 if self.present else 1, stdout="", stderr="")
        if argv[:2] == ["docker", "pull"]:
            self.calls.append(list(argv))
            if self.pull_seconds:
                time.sleep(self.pull_seconds)
            if self.pull_timeout:
                raise subprocess.TimeoutExpired(argv, 1800)
            return types.SimpleNamespace(returncode=self.pull_rc, stdout="", stderr="no space left" if self.pull_rc else "")
        return super().__call__(argv)


def test_the_image_is_downloaded_before_the_container_starts(tmp_path):
    runner = PullRunner()
    ag = agent_for(tmp_path, FakeApi(**{"/heartbeat": _beats(3)}), runner)
    assert run_serve(ag, _claim()) == "stop"
    kinds = [tuple(c[:2]) for c in runner.calls]
    assert runner.ran("docker", "pull") == [["docker", "pull", IMG]]  # by digest, exactly the image the customer chose
    assert kinds.index(("docker", "pull")) < kinds.index(("docker", "run"))


def test_an_image_already_on_the_computer_is_not_downloaded_again(tmp_path):
    runner = PullRunner(present=True)
    ag = agent_for(tmp_path, FakeApi(**{"/heartbeat": _beats(3)}), runner)
    assert run_serve(ag, _claim()) == "stop"
    assert runner.ran("docker", "pull") == [] and len(runner.ran("docker", "run")) == 1


@pytest.mark.parametrize("kw,reason", [({"pull_rc": 1}, "docker pull failed: no space left"), ({"pull_timeout": True}, "longer than 30 minutes")])
def test_a_failed_or_timed_out_download_ends_the_rental_before_anything_starts(tmp_path, kw, reason):
    runner = PullRunner(**kw)
    api = FakeApi(**{"/heartbeat": _beats(3)})
    ag = agent_for(tmp_path, api, runner)
    with pytest.raises(sa.SessionAgentError, match=reason):
        run_serve(ag, _claim())
    assert runner.ran("docker", "run") == []  # never started, so never billed
    assert f"/{SID}/started" not in api.paths() and f"/{SID}/ended" in api.paths()  # and the server is told it is over


def test_the_server_hears_from_the_computer_while_a_big_image_downloads(tmp_path, monkeypatch):
    monkeypatch.setattr(sa, "STARTUP_HEARTBEAT_SECONDS", 0.01)
    api = FakeApi(**{"/heartbeat": (200, {"stop": False})})
    beats_before_started = []
    real_post = api.post

    def post(path, body=None):
        if path.endswith("/started"):
            beats_before_started.extend(p for p in api.paths() if p.endswith("/heartbeat"))
        return real_post(path, body)

    api.post = post
    ag = agent_for(tmp_path, api, PullRunner(pull_seconds=0.3))

    async def go():
        task = asyncio.create_task(ag.serve(_claim(), X25519PrivateKey.generate()))
        while not beats_before_started:  # wait until the rental was marked started, then end it
            await asyncio.sleep(0.01)
            if task.done():
                break
        ag._aborts[SID] = "stop"
        return await asyncio.wait_for(task, 15)

    assert asyncio.run(go()) == "stop"
    assert len(beats_before_started) >= 3  # several keep-alives went out BEFORE the rental was marked started


def test_a_rental_the_server_ended_while_it_downloaded_never_starts(tmp_path, monkeypatch):
    monkeypatch.setattr(sa, "STARTUP_HEARTBEAT_SECONDS", 0.01)
    runner = PullRunner(pull_seconds=0.3)
    api = FakeApi(**{"/heartbeat": (200, {"stop": True, "reason": "stopped"})})
    ag = agent_for(tmp_path, api, runner)
    with pytest.raises(sa.SessionAgentError, match="stopped while it was starting"):
        run_serve(ag, _claim())
    assert runner.ran("docker", "run") == []
    assert f"/{SID}/ended" in api.paths()


def test_a_normal_command_keeps_its_120_seconds_and_the_slow_ones_get_long_limits(tmp_path, monkeypatch):
    seen = []

    def fake_run(argv, **kw):
        seen.append((list(argv[:3]), kw.get("timeout")))
        return types.SimpleNamespace(returncode=1 if argv[:3] == ["docker", "image", "inspect"] else 0, stdout="", stderr="")

    monkeypatch.setattr(sa.subprocess, "run", fake_run)
    ag = sa.SessionAgent(FakeApi(), _ex(), workdir=str(tmp_path))  # no runner handed in: the real defaults
    ag.pull_image(_claim())
    ag._unlock_workspace(SID)
    ag._run(["docker", "ps"])
    by = {tuple(a): t for a, t in seen}
    assert by[("docker", "image", "inspect")] == 120 and by[("docker", "ps")] == 120
    assert by[("docker", "pull", IMG)] == sa.PULL_TIMEOUT_SECONDS == 1800
    chmod = [t for a, t in seen if a[:2] == ["docker", "exec"]]
    assert chmod == [sa.UNLOCK_TIMEOUT_SECONDS]


def test_a_rental_that_asked_for_no_card_cannot_see_one(tmp_path):
    run = _run_for(tmp_path)
    none = sa.build_session_argv(_ex(), _claim(gpu_count=0), str(tmp_path / "o"), run)
    assert none[none.index("NVIDIA_VISIBLE_DEVICES=void") - 1] == "-e" and "--gpus" not in none
    one = sa.build_session_argv(_ex(), _claim(gpu_count=1), str(tmp_path / "o"), run)
    assert "NVIDIA_VISIBLE_DEVICES=void" not in one and "--gpus" in one  # a rental WITH a card is not told to hide it


def test_a_kit_session_is_unchanged_by_the_no_card_setting(tmp_path):
    argv = sa.build_session_argv(_ex(), _claim(rental=False, gpu_count=0, mode="tcp", tcp_port=8888, command=None), str(tmp_path / "o"), None)
    assert "NVIDIA_VISIBLE_DEVICES=void" not in argv
