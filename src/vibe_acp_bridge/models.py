"""Explicitly verified model routes; no automatic catalog expansion."""

from dataclasses import dataclass

from .acp import BridgeError


@dataclass(frozen=True)
class Model:
    id: str
    efforts: tuple[str, ...]
    default_effort: str
    context_window: int = 1048576

    def resolve_effort(self, value: str | None) -> str:
        if value is None:
            return self.default_effort
        if value not in self.efforts:
            raise BridgeError(
                f"Supported reasoning efforts for {self.id}: {', '.join(self.efforts)}.", 400
            )
        return value


MODELS = {
    model.id: model
    for model in (
        Model("mistral-large-4", ("low", "medium", "high"), "low"),
        Model("deepseek-v4-1-flash-1017", ("none",), "none"),
        Model("zai-glm-5-3", ("low", "high", "max"), "low"),
        Model("zai-glm-5-3-flash", ("low", "high", "max"), "low"),
        Model("zai-glm-5-3-flash-vibe-free", ("low", "high", "max"), "low", 262144),
    )
}


def get_model(value: str) -> Model:
    if not isinstance(value, str) or value not in MODELS:
        raise BridgeError("Unknown model. See /v1/models for supported routes.", 400)
    return MODELS[value]
