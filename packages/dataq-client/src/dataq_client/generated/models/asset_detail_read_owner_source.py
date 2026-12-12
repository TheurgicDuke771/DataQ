from enum import StrEnum


class AssetDetailReadOwnerSource(StrEnum):
    ASSET = "asset"
    NONE = "none"
    SUITE = "suite"

    def __str__(self) -> str:
        return str(self.value)
