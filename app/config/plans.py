"""Loading the plan definitions (config/plans.toml, TA_PLANS_FILE)."""

from __future__ import annotations

import tomllib
from pathlib import Path

from app.config.routing import ConfigError
from app.schemas.plans import PlanCatalog


def load_plans(path: Path) -> PlanCatalog:
    try:
        with path.open("rb") as fh:
            return PlanCatalog.model_validate(tomllib.load(fh))
    except OSError as exc:
        raise ConfigError(f"the plans file {path} cannot be read: {type(exc).__name__}") from exc
    except ValueError as exc:  # TOMLDecodeError and ValidationError are both ValueErrors
        raise ConfigError(f"the plans file {path} is invalid: {exc}") from exc
