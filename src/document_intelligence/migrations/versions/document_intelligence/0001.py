"""Private document processing metadata and transaction guard."""

from alembic import op

from src.document_intelligence.schema_v1 import GUARD, GUARD_ID, Base

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade():
    connection = op.get_bind()
    Base.metadata.create_all(connection, checkfirst=False)
    connection.execute(GUARD.insert().values(uid=GUARD_ID, revision=1))


def downgrade():
    raise RuntimeError("Roll back the service image. Retain all processing history.")
