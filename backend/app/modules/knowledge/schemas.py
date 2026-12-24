"""The question Knowledge searches with, and the facts its answer must respect."""

from pydantic import BaseModel, Field


class RetrievalBrief(BaseModel):
    # The search text is this question alone (W2-2): facts would push it out of
    # the embedding model's window and match documents on their numbers.
    question: str = Field(min_length=1)
    confirmed_fact_ids: list[str] = Field(default_factory=list)
    confirmed_fact_statements: list[str] = Field(default_factory=list)
