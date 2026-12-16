"""``scripts/check_pinned_deps.py``: pin discovery and the exit-code contract."""

from __future__ import annotations

import importlib.util
import tomllib
from pathlib import Path

_SPEC = importlib.util.spec_from_file_location(
    "check_pinned_deps", Path(__file__).resolve().parents[1] / "scripts" / "check_pinned_deps.py"
)
assert _SPEC and _SPEC.loader
cpd = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(cpd)

PYPROJECT = """
[project]
dependencies = ["websockets>=16,<17", "left-pad == 1.0"]
[project.optional-dependencies]
kokoro = ["mlx-audio==0.6.12", "numpy>=1.26"]
examples = ["pipecat-ai==1.4.0"]
extra = ["pkg[ext]==2.0 ; python_version >= '3.12'"]
[dependency-groups]
dev = ["pytest>=8", {include-group = "other"}]
other = ["tool==1.2.3"]
"""


def test_find_pins_reads_exact_pins_only() -> None:
    assert cpd.find_pins(tomllib.loads(PYPROJECT)) == {
        "left-pad": "1.0",
        "mlx-audio": "0.6.12",
        "pipecat-ai": "1.4.0",
        "pkg": "2.0",
        "tool": "1.2.3",
    }


def test_repo_pyproject_pins_mlx_audio_and_pipecat() -> None:
    repo = Path(__file__).resolve().parents[1]
    pins = cpd.find_pins(tomllib.loads((repo / "pyproject.toml").read_text()))
    assert {"mlx-audio", "pipecat-ai"} <= set(pins)


def _run(tmp_path, monkeypatch, latest: dict[str, str]) -> tuple[int, str]:
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text('[project.optional-dependencies]\nx = ["a==1", "b==2"]\n')
    report = tmp_path / "report.md"
    monkeypatch.setattr(cpd, "latest_version", lambda name: latest[name])
    code = cpd.main(["--pyproject", str(pyproject), "--report", str(report)])
    return code, report.read_text() if report.exists() else ""


def test_exit_zero_when_current(tmp_path, monkeypatch) -> None:
    code, report = _run(tmp_path, monkeypatch, {"a": "1", "b": "2"})
    assert code == 0 and "`a`" not in report


def test_exit_10_lists_only_packages_behind(tmp_path, monkeypatch) -> None:
    code, report = _run(tmp_path, monkeypatch, {"a": "1", "b": "3"})
    assert code == cpd.EXIT_OUTDATED
    assert "| `b` | `2` | `3` |" in report and "`a`" not in report


def test_exit_1_and_no_report_when_pypi_unreachable(tmp_path, monkeypatch) -> None:
    def boom(name: str) -> str:
        raise OSError("offline")

    monkeypatch.setattr(cpd, "latest_version", boom)
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text('[project.optional-dependencies]\nx = ["a==1"]\n')
    report = tmp_path / "report.md"
    assert cpd.main(["--pyproject", str(pyproject), "--report", str(report)]) == 1
    assert not report.exists()
