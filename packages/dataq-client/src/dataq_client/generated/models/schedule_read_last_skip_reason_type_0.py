from enum import StrEnum


class ScheduleReadLastSkipReasonType0(StrEnum):
    IMPORTED_SUITE = "imported_suite"
    INVALID_TARGET = "invalid_target"
    RUN_IN_FLIGHT = "run_in_flight"

    def __str__(self) -> str:
        return str(self.value)
