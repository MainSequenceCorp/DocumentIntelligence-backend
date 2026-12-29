"""Run as the separately authorized migration workload."""

from metatables import upgrade_application

if __name__ == "__main__":
    result = upgrade_application("src.document_intelligence.migrations:migration")
    print("DocumentIntelligence migration", result["revision"])
