from os import environ
from typing import Annotated

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    PositiveFloat,
    PositiveInt,
    SecretStr,
    model_validator,
)


def nonblank(value: str | SecretStr):
    text = value.get_secret_value() if isinstance(value, SecretStr) else value
    if not text.strip():
        raise ValueError("连接配置和凭据不能为空")
    return value


Credential = Annotated[SecretStr, AfterValidator(nonblank)]


class FileSettings(BaseModel):
    model_config = ConfigDict(
        frozen=True, hide_input_in_errors=True, extra="forbid", allow_inf_nan=False
    )

    endpoint: str = Field(pattern=r"\S")
    store_id: str | None = Field(default=None, pattern=r"\S")
    bucket: str = Field(pattern=r"\S")
    access_key: Credential
    secret_key: Credential
    secure: bool = True
    connect_timeout_seconds: PositiveFloat = 3
    read_timeout_seconds: PositiveFloat = 30

    @property
    def binding(self) -> tuple[str, str]:
        # 既有原件以首次登记的服务地址为标识。换址时可显式沿用该标识。
        return self.store_id or self.endpoint, self.bucket


class Settings(BaseModel):
    model_config = ConfigDict(
        frozen=True, hide_input_in_errors=True, allow_inf_nan=False
    )

    database_url: Credential
    max_request_bytes: PositiveInt
    max_members: PositiveInt
    max_response_bytes: PositiveInt
    max_calculation_steps: PositiveInt = 256
    max_calculation_work: PositiveInt = 1_000_000
    max_calculation_bytes: PositiveInt = 64 * 1024 * 1024
    calculation_timeout_ms: PositiveInt = 30_000
    statement_timeout_ms: PositiveInt
    pool_min_size: PositiveInt = 1
    pool_max_size: PositiveInt = 4
    pool_timeout_seconds: PositiveFloat = 30
    files: FileSettings | None = None

    @model_validator(mode="after")
    def pool_bounds(self):
        if self.pool_min_size > self.pool_max_size:
            raise ValueError("连接池最小连接数不能大于最大连接数")
        return self

    @classmethod
    def from_env(cls) -> "Settings":
        values = {
            name: environ[key]
            for name in cls.model_fields
            if (key := "SULIU_" + name.upper()) in environ
        }
        if "files" in values:
            values["files"] = FileSettings.model_validate_json(values["files"])
        return cls.model_validate(values)
