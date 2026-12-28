from dataclasses import dataclass, field


@dataclass(frozen=True)
class Identity:
    organization: str
    subject: str
    actor: str
    delegation: str | None = None
    role: str | None = None
    recipient: str | None = None

    @property
    def response_recipient(self) -> str:
        """同步响应回到已核执行端。独立接收端标识只能由凭据核验方指定。"""
        return self.recipient or self.actor


@dataclass(frozen=True)
class RequestContext:
    identity: Identity
    request_ref: str
    domain: str
    purpose: str
    scope: tuple[str, ...]

    def with_inputs(self, inputs):
        """只有回放原交接或生产依据时才携带固定切面。"""
        return ReplayContext(
            self.identity,
            self.request_ref,
            self.domain,
            self.purpose,
            self.scope,
            inputs or {},
        )

    def virtual_input(self, content):
        return None


@dataclass(frozen=True)
class ReplayContext(RequestContext):
    inputs: dict = field(repr=False, compare=False)

    def virtual_input(self, content):
        return self.inputs.get(str(content))
