"""What the raccoon's conversations cost, by workspace and month."""

from raccoon.models.db import db


class ChatSpend(db.Model):
    """One workspace's amount for one month, in millionths of a dollar.

    A deleted workspace leaves its amount without a name, so the month's total stays right.
    """

    __tablename__ = "chat_spend"
    __table_args__ = (
        db.UniqueConstraint("month", "workspace_id", name="uq_chat_spend_month_workspace"),
        db.CheckConstraint("micros >= 0", name="ck_chat_spend_micros"),
    )

    id = db.Column(db.Integer, primary_key=True)
    month = db.Column(db.Date, nullable=False)
    workspace_id = db.Column(
        db.Integer, db.ForeignKey("workspaces.id", ondelete="SET NULL", name="fk_chat_spend_workspace_id"),
    )
    micros = db.Column(db.BigInteger, nullable=False)
