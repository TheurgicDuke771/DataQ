from enum import StrEnum


class ChannelDeliveryReadState(StrEnum):
    DELIVERED = "delivered"
    FAILED = "failed"
    NEVER_ATTEMPTED = "never_attempted"
    SKIPPED = "skipped"

    def __str__(self) -> str:
        return str(self.value)
