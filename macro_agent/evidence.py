import re
import json
from decimal import Decimal
from pathlib import Path
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field


class Item(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    id: str = Field(pattern=r"^[A-Za-z0-9_.-]+$")
    kind: Literal["calendar", "cot", "lf_delta", "research", "news"]
    source: str = Field(min_length=1)
    published_at: AwareDatetime
    currencies: list[str] = Field(min_length=1)
    title: str = Field(min_length=1)
    body: str = ""
    url: str | None = None
    page: int | None = Field(default=None, ge=1)
    actual: Decimal | None = None
    forecast: Decimal | None = None
    long_pos: int | None = Field(default=None, ge=0)
    short_pos: int | None = Field(default=None, ge=0)
    delta: Decimal | None = None
    previous_delta: Decimal | None = None
    unit: str | None = None

    received_at: AwareDatetime | None = None
    report_date: str | None = None
    measures: dict[str, Decimal] = Field(default_factory=dict)
    previous: Decimal | None = None

    higher_is: Literal["positive","negative"] | None = None

    def covered_currencies(self):
        excluded = {"INR", "CNY", "CNH", "INDIAN RUPEE", "CHINESE YUAN", "RENMINBI"}
        return [c for c in self.currencies if c.upper() not in excluded]

    def in_coverage(self):
        if not self.covered_currencies():
            return False
        return not re.match(r"^(?:India|Indian|China|Chinese|PBoC|RBI|Reserve Bank of India|People.s Bank of China)\b",
                            self.title.strip(), re.I)

    def facts(self):
        fields = ("actual", "previous", "forecast", "long_pos", "short_pos", "delta", "previous_delta")
        facts = {k: getattr(self, k) for k in fields if getattr(self, k) is not None}
        facts.update(self.measures)
        if self.actual is not None and self.forecast is not None:
            facts["surprise"] = self.actual - self.forecast
        if self.long_pos is not None and self.short_pos is not None:
            facts["net_pos"] = self.long_pos - self.short_pos
        if self.delta is not None and self.previous_delta is not None:
            facts["delta_change"] = self.delta - self.previous_delta
        output = {key: str(value) for key, value in facts.items()}
        if "surprise" in facts and self.higher_is:
            surprise = facts["surprise"]
            output["surprise_direction"] = ("neutral" if surprise == 0 else "positive"
                if (surprise > 0) == (self.higher_is == "positive") else "negative")
        return output


def read_items(path: Path):
    items = [Item.model_validate(row) for row in json.loads(path.read_text())]
    if len({item.id for item in items}) != len(items):
        raise ValueError("Evidence IDs must be unique")
    return items
