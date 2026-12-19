import json
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class ChatInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, strict=True)
    message: str = Field(min_length=1, max_length=4000)


class Citation(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    chunk_id: str = Field(min_length=1, max_length=100)
    quote: str = Field(min_length=1, max_length=600)


class Answer(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    answer: str = Field(min_length=1, max_length=2000)
    citations: list[Citation] = Field(max_length=5)
    abstain: bool
    abstain_reason: Literal["no_fixture_evidence"] | None

    @model_validator(mode="after")
    def evidence_matches_decision(self) -> "Answer":
        if self.abstain and (self.citations or self.abstain_reason is None):
            raise ValueError("abstentions require a reason and have no citations")
        if not self.abstain and (not self.citations or self.abstain_reason is not None):
            raise ValueError("grounded answers require citations and have no abstention reason")
        return self


class PolicyFixture(BaseModel):
    questions: list[str] = Field(min_length=1)
    grounded_answer: Answer
    abstention: Answer

    @model_validator(mode="after")
    def check_answers(self) -> "PolicyFixture":
        if self.grounded_answer.abstain or not self.abstention.abstain:
            raise ValueError("fixture requires a grounded answer and an abstention")
        return self

    def validate_answer(self, draft: str, message: str) -> Answer:
        answer = Answer.model_validate_json(draft)
        expected = self.grounded_answer if message in self.questions else self.abstention
        if answer != expected:
            raise ValueError("draft differs from the approved fixture")
        return answer


def load_fixture() -> PolicyFixture:
    data = json.loads(Path(__file__).with_name("policy_fixture.json").read_text(encoding="utf-8"))
    return PolicyFixture.model_validate(data)
