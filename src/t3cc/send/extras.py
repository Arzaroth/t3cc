from dataclasses import asdict, dataclass, field

from resumove.archive import Manifest

from t3cc.errors import T3ccError

KEY = "t3cc"


@dataclass(frozen=True)
class Extras:
    """What t3cc adds to resumove's session archive manifest, under `extra["t3cc"]`."""

    environment: str | None = None
    target_root: str | None = None
    clone: str | None = None
    hooks: dict[str, str] = field(default_factory=dict)

    def as_extra(self) -> dict:
        return {KEY: asdict(self)}

    @classmethod
    def of(cls, manifest: Manifest) -> "Extras":
        data = manifest.extra.get(KEY, {})
        try:
            return cls(**data)
        except TypeError as error:
            raise T3ccError(f"the session archive's t3cc fields are malformed: {error}") from None
