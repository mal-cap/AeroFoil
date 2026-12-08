"""Add per-user session token

Revision ID: a7c3e9f1b2d4
Revises: d8e7f6a5b4c3

Browser sessions and remember-me cookies now carry "<id>:<session_token>"
instead of the bare user id. Every existing user gets a fresh token here, so
sessions issued before this upgrade stop working and users log in once again.
"""

import secrets

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = 'a7c3e9f1b2d4'
down_revision = 'd8e7f6a5b4c3'
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    existing = {col['name'] for col in sa.inspect(bind).get_columns('user')}
    if 'session_token' not in existing:
        # SQLite requires batch ops for ALTER TABLE.
        with op.batch_alter_table('user') as batch_op:
            batch_op.add_column(sa.Column('session_token', sa.String(length=64), nullable=True))

    user_ids = [row[0] for row in bind.execute(sa.text('SELECT id FROM "user"')).fetchall()]
    for user_id in user_ids:
        bind.execute(
            sa.text('UPDATE "user" SET session_token = :token WHERE id = :user_id'),
            {'token': secrets.token_urlsafe(32), 'user_id': user_id},
        )


def downgrade():
    with op.batch_alter_table('user') as batch_op:
        batch_op.drop_column('session_token')
