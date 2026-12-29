"""Run once per minute. In explicit local mode this also executes queued work."""

from src.document_intelligence.maintenance import recover
from src.document_intelligence.runtime import configured

if __name__ == "__main__":
    recover(configured())
