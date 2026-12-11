from enum import StrEnum


class ChannelDeliveryReadScope(StrEnum):
    SUITE = "suite"
    WORKSPACE = "workspace"

    def __str__(self) -> str:
        return str(self.value)
