"""The bot image installs its large packages before it copies the code."""

from pathlib import Path

DOCKERFILE = Path(__file__).parents[1] / "Dockerfile"
LINES = DOCKERFILE.read_text().replace("\\\n", " ").splitlines()


def packages_step(steps):
    return next(i for i, step in enumerate(steps) if "[${NEXUS_ARC_EXTRAS}]" in step)


def test_a_code_change_does_not_reinstall_the_packages():
    steps = [line for line in LINES if line.startswith(("COPY", "RUN"))]
    packages = packages_step(steps)
    code = steps.index("COPY nexus /nexus-arc/nexus")
    # Docker repeats every step after the first one whose files changed.
    assert packages < code
    assert not [step for step in steps[:packages] if step.startswith("COPY") and "pyproject.toml" not in step]
    # The real package must replace the empty one of the same version, without its packages.
    install = steps[code + 1]
    assert "--force-reinstall" in install and "--no-deps" in install and install.endswith(" /nexus-arc")


def test_pytorch_comes_without_graphics_card_packages_by_default():
    assert 'ARG TORCH_INDEX_URL="https://download.pytorch.org/whl/cpu"' in LINES
    assert 'PIP_EXTRA_INDEX_URL="${TORCH_INDEX_URL}"' in LINES[packages_step(LINES)]
