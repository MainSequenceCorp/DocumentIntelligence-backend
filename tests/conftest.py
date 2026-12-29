"""Offline test imports must not restore a developer's saved SDK credentials."""

import os

os.environ["MAINSEQUENCE_AUTH_MODE"] = "workload_identity"
os.environ["MAINSEQUENCE_ENDPOINT"] = "https://example.invalid"
