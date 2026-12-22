from __future__ import annotations

from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

# Primary keys are int4: a larger value can't exist and would fail in the driver.
MAX_ID = 2_147_483_647
Id = Annotated[int, Field(ge=1, le=MAX_ID)]
MAX_OFFSET = 100_000


class ORMModel(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class ErrorResponse(BaseModel):
    detail: str
    code: str


class Page[T](BaseModel):
    items: list[T]
    total: int
    limit: int = Field(ge=1)
    offset: int = Field(ge=0)
