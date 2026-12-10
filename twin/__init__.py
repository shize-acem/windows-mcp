"""Digital twins of desktop workflows, built from Workflow Recorder sessions. See model.py, build.py, export.py.

    python -m twin build NAME RECORDING_FOLDER [RECORDING_FOLDER ...]   build (or add a version of) a twin
    python -m twin check NAME RECORDING_FOLDER                          compare a new recording with the twin
    python -m twin simulate NAME [--runs 1000]                          time distribution of the workflow
    python -m twin list                                                 recordings and twins
"""
import os
from pathlib import Path


def recordings_dir() -> Path:
    """The Workflow Recorder's default folder (WORKFLOW_RECORDER_DIR for tests)."""
    return Path(os.environ.get("WORKFLOW_RECORDER_DIR") or Path.home() / "Videos" / "Workflow_recordings")


def twins_dir() -> Path:
    return recordings_dir() / "_twins"
