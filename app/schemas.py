from pydantic import BaseModel, ConfigDict, Field

from app.prompt import REFUSAL_PREFIX


class ChatRequest(BaseModel):
    # Room for a pasted job description ("is he a fit for this role?"), about 2.5k tokens at most.
    message: str = Field(..., min_length=2, max_length=10_000)


class ContactRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    # One line only, because it goes into the subject of the email. \w asks for a letter or number, so that
    # spaces, dots or invisible characters don't count as a name or a message.
    name: str = Field(..., max_length=100, pattern=r"^[^\r\n]*\w[^\r\n]*$")
    email: str = Field(..., max_length=254, pattern=r"^[^\s@<>,;]+@[^\s@<>,;]+\.[^\s@<>,;]+$")
    message: str = Field(..., max_length=5_000, pattern=r"\w")
    # Hidden from people. Only bots fill it in.
    website: str = Field("", max_length=1_000)


class ChatResponse(BaseModel):
    answer: str
    sources: list[str] = []
    blocked: bool = False
    rate_limit_enabled: bool = True
    remaining: int
    reset_in_seconds: int
    cached: bool = False
    provider: str | None = None

    @property
    def is_refusal(self) -> bool:
        # The model doesn't always set "blocked", but its refusals always open with the fixed sentence.
        return self.blocked or not self.answer or self.answer.startswith(REFUSAL_PREFIX)


class RateLimitState(BaseModel):
    allowed: bool
    rate_limit_enabled: bool = True
    remaining: int
    reset_in_seconds: int
