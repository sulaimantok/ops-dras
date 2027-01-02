"""Add Account Center profile, avatar blob, preferences, and session_version columns."""
from alembic import op
import sqlalchemy as sa

revision = "20270102_4b_user_account_center"
down_revision = "20270101_08"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("users", sa.Column("display_name", sa.String(length=80)))
    op.add_column("users", sa.Column("avatar_color", sa.String(length=16)))
    op.add_column("users", sa.Column("avatar_blob", sa.LargeBinary()))
    op.add_column("users", sa.Column("avatar_mime", sa.String(length=32)))
    op.add_column("users", sa.Column("avatar_updated_at", sa.DateTime()))
    op.add_column("users", sa.Column("preferences_json", sa.Text()))
    op.add_column(
        "users",
        sa.Column("session_version", sa.Integer(), nullable=False, server_default="1"),
    )
    op.add_column("users", sa.Column("last_login_at", sa.DateTime()))


def downgrade():
    with op.batch_alter_table("users") as batch:
        batch.drop_column("last_login_at")
        batch.drop_column("session_version")
        batch.drop_column("preferences_json")
        batch.drop_column("avatar_updated_at")
        batch.drop_column("avatar_mime")
        batch.drop_column("avatar_blob")
        batch.drop_column("avatar_color")
        batch.drop_column("display_name")
