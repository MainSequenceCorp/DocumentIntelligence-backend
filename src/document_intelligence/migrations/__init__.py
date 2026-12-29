from metatables.migrations import (
    build_alembic_version_metatable,
    build_metatable_migration_provider,
)

from ..schema_v1 import MODELS, NAMESPACE, Base

migration = build_metatable_migration_provider(
    package="src.document_intelligence",
    migration_namespace=NAMESPACE,
    script_location="src.document_intelligence.migrations:",
    version_location_prefix="src.document_intelligence.migrations:versions",
    target_metadata=Base.metadata,
    alembic_registry=build_alembic_version_metatable(
        class_name="DocumentIntelligenceVersion",
        namespace=NAMESPACE,
        identifier="document_intelligence.alembic_version",
        schema=None,
        table_name="di__alembic_version",
    ),
    metatable_models=MODELS,
    branch_access={NAMESPACE: "data_writer"},
)
