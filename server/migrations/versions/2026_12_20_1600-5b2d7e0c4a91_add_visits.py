"""add visit plans, agent settings and resident visit location

Revision ID: 5b2d7e0c4a91
Revises: aa969dc9ee83
Create Date: 2026-12-20 16:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '5b2d7e0c4a91'
down_revision: Union[str, Sequence[str], None] = 'aa969dc9ee83'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('residents', sa.Column('visit_location', sa.String(length=50), nullable=True))
    op.create_table(
        'visit_plans',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('resident_id', sa.Integer(), nullable=False),
        sa.Column('due_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('reason', sa.Text(), nullable=False),
        sa.Column('status', sa.Enum('pending', 'done', 'cancelled', name='visitstatus', native_enum=False, length=30),
                  nullable=False),
        sa.Column('session_id', sa.Integer(), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('done_at', sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(['resident_id'], ['residents.id']),
        sa.ForeignKeyConstraint(['session_id'], ['test_sessions.id']),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index(op.f('ix_visit_plans_resident_id'), 'visit_plans', ['resident_id'], unique=False)
    op.create_table(
        'agent_settings',
        sa.Column('key', sa.String(length=50), nullable=False),
        sa.Column('value', sa.JSON(), nullable=False),
        sa.PrimaryKeyConstraint('key'),
    )


def downgrade() -> None:
    op.drop_table('agent_settings')
    op.drop_index(op.f('ix_visit_plans_resident_id'), table_name='visit_plans')
    op.drop_table('visit_plans')
    op.drop_column('residents', 'visit_location')
