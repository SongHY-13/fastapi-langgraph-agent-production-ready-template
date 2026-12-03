"""Bind a consultation session to its entry scene and retain eligible admission decisions."""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "consultation_scene_safety_v05"
down_revision = "consultation_current_v04"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Preserve historical sessions as general and leave old decisions unverified."""
    op.add_column("consultation_sessions", sa.Column("scene", sa.String(), nullable=False, server_default="general"))
    op.create_check_constraint(
        "ck_consultation_session_scene", "consultation_sessions", "scene IN ('general', 'home_psych', 'youth_psych')"
    )
    op.add_column("consultation_turns", sa.Column("admission_safety", JSONB()))


def downgrade() -> None:
    """Remove the additional context fields."""
    op.drop_column("consultation_turns", "admission_safety")
    op.drop_constraint("ck_consultation_session_scene", "consultation_sessions", type_="check")
    op.drop_column("consultation_sessions", "scene")
