"""Every bot gets an image, on a stage whose locked packages are the ones the bot asks for and the other jobs test."""

import re
import subprocess
import sys
from pathlib import Path

import pytest
from packaging.requirements import Requirement

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

import bot_images  # noqa: E402

DOCKERFILE = (ROOT / "docker" / "bot.Dockerfile").read_text()
LOCKS = {
    "plain": ["docker/base.lock.txt"],
    "arr": ["docker/base.lock.txt"],
    "pictures": ["docker/base.lock.txt", "bot-templates-requirements.lock.txt"],
    "call": ["docker/base.lock.txt", "docker/voice.lock.txt"],
    "film": ["docker/base.lock.txt", "docker/voice.lock.txt"],
}


def pins(*locks):
    found = {}
    for lock in locks:
        found |= dict(re.findall(r"^([a-z0-9._-]+)==([^ \\]+)", (ROOT / lock).read_text(), re.MULTILINE))
    return found


def requirements(bot):
    lines = (ROOT / "bots" / bot / "requirements.txt").read_text().splitlines()
    return [Requirement(line) for line in lines if line.strip() and not line.startswith("#")]


def test_every_bot_folder_has_an_image_or_a_reason():
    folders = {p.parent.name for p in (ROOT / "bots").glob("*/requirements.txt")}
    assert folders == set(bot_images.image_bots()) | set(bot_images.NO_IMAGE)


@pytest.mark.parametrize("bot", bot_images.image_bots())
def test_the_image_has_the_packages_the_bot_asks_for(bot):
    installed = pins(*LOCKS[bot_images.stage_of(bot)])
    for wanted in requirements(bot):
        if wanted.name != "slim-m":
            assert wanted.specifier.contains(installed[wanted.name]), f"{bot} asks for {wanted}, the image has {installed[wanted.name]}"


@pytest.mark.parametrize("bot", bot_images.image_bots())
def test_a_shared_folder_is_in_the_image_of_the_bot_that_imports_it(bot):
    code = "\n".join(p.read_text() for p in (ROOT / "bots" / bot).glob("*.py") if not p.name.startswith("test_"))
    assert bool(re.search(r"^(?:from|import) arrkit\b", code, re.MULTILINE)) == (bot_images.stage_of(bot) == "arr")


def test_a_bot_that_starts_ffmpeg_gets_it():
    for bot in bot_images.image_bots():
        code = "\n".join(p.read_text() for p in (ROOT / "bots" / bot).glob("*.py"))
        if "ffmpeg_binary" in code:
            assert bot_images.stage_of(bot) == "film", bot


def test_the_images_hold_the_versions_the_tests_run_with():
    tested, tested_calls = pins("bot-templates-requirements.lock.txt"), pins("slimbots/requirements-livekit.lock.txt")
    base, voice = pins("docker/base.lock.txt"), pins("docker/voice.lock.txt")
    assert base == {name: tested[name] for name in base}
    assert voice["livekit"] == tested_calls["livekit"]
    assert voice["protobuf"] == tested_calls["protobuf"]
    assert voice["pillow"] == tested["pillow"]


def test_every_stage_named_is_in_the_dockerfile():
    stages = set(re.findall(r"^FROM \S+ AS (\w+)$", DOCKERFILE, re.MULTILINE))
    assert {bot_images.stage_of(bot) for bot in bot_images.image_bots()} == set(LOCKS) == stages - {"python", "library"}


def test_the_python_image_is_pinned_by_digest():
    outside = [line for line in re.findall(r"^FROM (\S+)", DOCKERFILE, re.MULTILINE) if ":" in line]
    assert len(outside) == 1 and re.fullmatch(r"python:3\.12-\S+@sha256:[0-9a-f]{64}", outside[0])


def test_the_health_check_waits_as_long_as_the_library_does():
    health = pytest.importorskip("slimbots.health")
    assert f'-newermt "{health.STALE_SECONDS:.0f} seconds ago"' in DOCKERFILE


def test_the_bake_file_pushes_by_digest_only_when_asked():
    local = bot_images.bake_file(["greeter"])
    assert local["group"]["default"]["targets"] == ["greeter"]
    assert local["target"]["greeter"]["args"] == {"BOT": "greeter", "STAGE": "plain"}
    assert "output" not in local["target"]["greeter"]

    pushed = bot_images.bake_file(["greeter"], registry="ghcr.io/me/bots", version="0.32.0")["target"]["greeter"]
    assert pushed["output"] == ["type=image,name=ghcr.io/me/bots/greeter,push-by-digest=true,name-canonical=true,push=true"]
    assert pushed["labels"]["org.opencontainers.image.version"] == "0.32.0"
    assert pushed["attest"] == ["type=provenance,mode=max", "type=sbom"]


def test_an_unknown_bot_is_refused():
    run = subprocess.run([sys.executable, str(ROOT / "scripts" / "bot_images.py"), "--only", "nope"], capture_output=True, text=True, check=False)
    assert run.returncode == 2
    assert "nope" in run.stderr


@pytest.mark.parametrize("ignored", ["docker/bot.Dockerfile.dockerignore", "docs/getting-started.md"])
def test_a_bots_token_and_data_stay_out_of_an_image(ignored):
    lines = (ROOT / ignored).read_text().splitlines()
    assert {"**/.env*", "**/*.db*", "**/*.pem"} <= set(lines), ignored


def test_a_workflow_step_fails_with_the_command_it_loops_over():
    for workflow in (ROOT / ".github" / "workflows").glob("*.yml"):
        assert not re.search(r"for \w+ in [\"']?\$\((?!seq )", workflow.read_text()), f"{workflow.name}: put the list into a variable first"
