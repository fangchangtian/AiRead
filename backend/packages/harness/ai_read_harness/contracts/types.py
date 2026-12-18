from typing import Annotated, TypeAlias

from pydantic import Field, JsonValue, StringConstraints

Identifier: TypeAlias = Annotated[str, StringConstraints(pattern=r"^\S+$")]
NonnegativeInt: TypeAlias = Annotated[int, Field(ge=0)]
JSONObject: TypeAlias = dict[str, JsonValue]
NonblankText: TypeAlias = Annotated[str, StringConstraints(pattern=r"\S")]
