"""``[features.adapt]``: conservative defaults for a 24 GB fanless Mac."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    # Share of task families kept out of training for the promotion gate.
    holdout_percent: Annotated[int, Field(ge=5, le=50)] = 20
    min_train_examples: Annotated[int, Field(ge=1, le=10000)] = 8
    min_heldout_examples: Annotated[int, Field(ge=1, le=10000)] = 4
    iterations: Annotated[int, Field(ge=1, le=5000)] = 60
    # mlx-lm's first memory advice is batch size one; larger is not offered.
    batch_size: Literal[1] = 1
    num_layers: Annotated[int, Field(ge=1, le=36)] = 4
    rank: Annotated[int, Field(ge=1, le=64)] = 8
    scale: Annotated[float, Field(gt=0, le=64, strict=False)] = 20.0
    learning_rate: Annotated[float, Field(gt=0, le=0.01, strict=False)] = 0.00002
    # Longer examples are left out, never truncated: a cut example teaches a cut reply.
    max_sequence_tokens: Annotated[int, Field(ge=256, le=8192)] = 4096
    save_every: Annotated[int, Field(ge=1, le=1000)] = 10
    grad_checkpoint: bool = True
    seed: Annotated[int, Field(ge=0, le=2**31 - 1)] = 0
    time_limit_seconds: Annotated[int, Field(ge=1, le=6 * 3600)] = 1800
    memory_limit_gb: Annotated[int, Field(ge=4, le=20)] = 12
    # Training on battery drains a fanless laptop quickly; the owner may still choose it.
    allow_battery: bool = False
    evaluation_max_tokens: Annotated[int, Field(ge=64, le=1024)] = 256
    evaluation_time_limit_seconds: Annotated[int, Field(ge=10, le=3 * 3600)] = 1800
