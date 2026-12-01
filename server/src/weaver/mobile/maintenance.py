"""The resident daemon's phone task: finish journaled operations, age alert bodies."""

import logging
from collections.abc import Callable
from datetime import datetime

from weaver.alert.history import AlertHistory
from weaver.config import ServerConfig

from .applier import MobileApplier
from .store import MobileStore

logger = logging.getLogger("weaver.mobile")


class MobileRuntime:
    """Maintenance task of the resident daemon."""

    def __init__(
        self,
        config: ServerConfig,
        store: MobileStore,
        applier: MobileApplier,
        alerts: AlertHistory,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.config = config
        self.alerts = alerts
        self.store = store
        self.applier = applier
        self.clock = clock or store.clock
        self._recovered = False

    def run(self) -> None:
        if not self._recovered:
            self.applier.recover()
            self._recovered = True
        self.applier.run()
        devices = [
            device.device_id
            for device in self.store.devices()
            if device.active and "review" in device.scopes
        ]
        logger.info(
            "alert retention waiting_review_devices=%d",
            self.alerts.waiting_devices(devices),
        )
        self.alerts.collect(self.config.mobile.alert_body_days, devices, self.clock())
