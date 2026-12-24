from pydantic import BaseModel, ConfigDict, Field


class AnalysisCitation(BaseModel):
    chunk_id: int = Field(gt=0)


class QuotedCitation(AnalysisCitation):
    quote: str = Field(
        min_length=1, description="从该片段原样抄的一小段原文，包含答案用到的数字"
    )


class AnswerCitation(AnalysisCitation):
    # Asked for only with number placeholders on; anything else is no quote.
    quote: object = None


class AnalysisResult(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    answer: str = Field(min_length=1)
    citations: list[AnswerCitation] = Field(min_length=1)
