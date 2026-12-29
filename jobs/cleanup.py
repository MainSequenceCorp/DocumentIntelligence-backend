from src.document_intelligence.maintenance import cleanup
from src.document_intelligence.runtime import configured

if __name__ == "__main__":
    stats = cleanup(configured())
    print(stats)
    if stats["failed"]:
        raise SystemExit(1)
