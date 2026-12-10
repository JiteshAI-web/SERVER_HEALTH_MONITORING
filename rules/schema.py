"""Safe, declarative rule configuration."""
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

Severity = Literal["WARNING", "CRITICAL"]
RULE_ID = r"^(?:CPU|DISK|RAM|GPU|PSU|NET|FS|DB|APP)-\d{3}(?:-[A-Z]+)?$"


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class Condition(StrictModel):
    metric: str | None = None
    op: Literal["gt", "ge", "lt", "le", "eq", "ne"] | None = None
    value: float | None = None
    all: list["Condition"] | None = Field(None, min_length=1)
    any: list["Condition"] | None = Field(None, min_length=1)

    @model_validator(mode="after")
    def check_form(self):
        leaf = (self.metric, self.op, self.value)
        if self.all is not None or self.any is not None:
            if (self.all is not None and self.any is not None) or any(value is not None for value in leaf):
                raise ValueError("Use exactly one condition group or one metric comparison")
        elif not self.metric or self.op is None or self.value is None:
            raise ValueError("A metric, operator and numeric value are required")
        return self

    def metrics(self):
        if self.metric is not None:
            return {self.metric}
        return set().union(*(condition.metrics() for condition in (self.all or self.any or [])))


class Rule(StrictModel):
    id: str = Field(pattern=RULE_ID)
    severity: Severity
    priority: int = Field(0, ge=0)
    duration_seconds: float = Field(0, ge=0)
    when: Condition
    clear_when: Condition
    explanation: str = Field(min_length=1)
    action: str = Field(min_length=1)


class DataRule(StrictModel):
    id: str = Field("CPU-013", pattern=RULE_ID)
    required_metrics: list[str] = Field(min_length=1)
    intervals: int = Field(3, ge=1)


class RecoveryRule(StrictModel):
    id: str = Field("CPU-014", pattern=RULE_ID)
    duration_seconds: float = Field(120, ge=0)


class KnowledgeBase(StrictModel):
    rules: list[Rule] = Field(min_length=1)
    data_failure: DataRule
    recovery: RecoveryRule

    @model_validator(mode="after")
    def unique_ids(self):
        ids = [rule.id for rule in self.rules] + [self.data_failure.id, self.recovery.id]
        if len(set(ids)) != len(ids):
            raise ValueError("Duplicate rule ID")
        return self


def load_rules(path: Path) -> KnowledgeBase:
    return KnowledgeBase.model_validate(yaml.safe_load(path.read_text()))
