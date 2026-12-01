"""Private Alert bodies served to the phone over HTTP (ADR-049 / I3).

Receipt ack never means dismiss. The phone owns the (server_id, alert_id)
ledger, including notification publication and local read/dismiss state.
"""

from weaver.db.database import Database
from weaver.schema import Alert

from .history import AlertHistory


class AlertDelivery:
    def __init__(self, database: Database) -> None:
        self.history = AlertHistory(database)

    def publish_alert(self, alert: Alert) -> None:
        """The detector must stage the body and history before delivery.

        A staged body is what ``/alerts`` serves; delivery only checks it.
        """
        if self.history.body(alert.alert_id) != alert:
            raise ValueError("alert_not_staged")
