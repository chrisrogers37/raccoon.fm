"""Add OAuth agent grants: the oauth token class and the code and refresh digests."""

import sqlalchemy as sa
from alembic import op

revision = "121000000005"
down_revision = "121000000004"
branch_labels = None
depends_on = None


def _token_classes(classes):
    if op.get_bind().dialect.name != "sqlite":
        op.drop_constraint("ck_agent_grants_token_class", "agent_grants", type_="check")
        op.create_check_constraint("ck_agent_grants_token_class", "agent_grants", f"token_class IN ({classes})")
        return
    # SQLite rebuilds the table, and with foreign keys on, dropping the old one cascades into the credentials.
    # Keep them aside through the rebuild. The rebuild also keeps the table's AUTOINCREMENT.
    op.execute("CREATE TEMP TABLE _agent_credentials_keep AS SELECT * FROM agent_credentials")
    bind = op.get_bind()
    high_water = bind.exec_driver_sql("SELECT seq FROM sqlite_sequence WHERE name = 'agent_grants'").scalar()
    with op.batch_alter_table("agent_grants", table_kwargs={"sqlite_autoincrement": True}) as batch:
        batch.drop_constraint("ck_agent_grants_token_class", type_="check")
        batch.create_check_constraint("ck_agent_grants_token_class", f"token_class IN ({classes})")
    if high_water is not None:
        # The rebuild restarts the counter at the surviving rows, so ids of pruned grants would be reused.
        done = bind.exec_driver_sql("UPDATE sqlite_sequence SET seq = ? WHERE name = 'agent_grants'", (high_water,))
        if not done.rowcount:
            bind.exec_driver_sql("INSERT INTO sqlite_sequence (name, seq) VALUES ('agent_grants', ?)", (high_water,))
    op.execute("DELETE FROM agent_credentials")
    op.execute("INSERT INTO agent_credentials SELECT * FROM _agent_credentials_keep")
    op.execute("DROP TABLE _agent_credentials_keep")


def upgrade():
    _token_classes("'manual', 'oauth'")
    op.create_table(
        "agent_oauth_artifacts",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("kind", sa.String(8), nullable=False),
        sa.Column("digest", sa.String(64), nullable=False, unique=True),
        sa.Column("workspace_id", sa.Integer(), sa.ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False),
        sa.Column("grant_id", sa.Integer(), sa.ForeignKey("agent_grants.id", ondelete="CASCADE")),
        sa.Column("client_id", sa.String(120), nullable=False),
        sa.Column("redirect_uri", sa.String(200)),
        sa.Column("challenge", sa.String(64)),
        sa.Column("replace_ref", sa.String(22)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("used_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint("kind IN ('code', 'refresh', 'decision')", name="ck_agent_oauth_artifacts_kind"),
    )
    op.create_index("ix_agent_oauth_artifacts_grant", "agent_oauth_artifacts", ["grant_id"])
    op.create_index("ix_agent_oauth_artifacts_expires_at", "agent_oauth_artifacts", ["expires_at"])


def downgrade():
    op.drop_table("agent_oauth_artifacts")
    oauth = "SELECT id FROM agent_grants WHERE token_class = 'oauth'"
    op.execute(f"DELETE FROM agent_credentials WHERE grant_id IN ({oauth})")
    op.execute("DELETE FROM agent_grants WHERE token_class = 'oauth'")
    _token_classes("'manual'")
