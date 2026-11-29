from pydantic import BaseModel, Field, field_validator, model_validator
from datetime import datetime
from typing import ClassVar, Optional
from enum import Enum

from app.core.quran_thumn import WARSH_VERSE_COUNTS
from app.schemas.dates import checked_text_date
from app.schemas.fields import PartialUpdate


def range_problem(from_surah: int, to_surah: int, from_verse: int, to_verse: int) -> Optional[str]:
    """Why a memorized range is impossible, or None. Shared by creation and update."""
    if from_verse > WARSH_VERSE_COUNTS[from_surah - 1] or to_verse > WARSH_VERSE_COUNTS[to_surah - 1]:
        return "This verse does not exist in the surah"
    # A surah may be listed backwards (reverse memorization), but not its verses.
    if from_surah == to_surah and to_verse < from_verse:
        return "The last verse comes before the first verse"
    return None


class AchievementType(str, Enum):
    NORMAL = "normal"
    SMALL = "small"
    BIG = "big"
    
    def __str__(self):
        return self.value


class AchievementBase(BaseModel):
    from_surah: int = Field(..., ge=1, le=114, example=2)  # Chapter number 1-114
    to_surah: int = Field(..., ge=1, le=114, example=2)    # Chapter number 1-114
    from_verse: int = Field(..., gt=0, example=1)
    to_verse: int = Field(..., gt=0, example=10)
    note: Optional[str] = Field(None, example="Good memorization")
    achievement_type: AchievementType = Field(default=AchievementType.NORMAL, example="normal")
    date: Optional[str] = Field(None, description="Date in DD-MM-YYYY format", example="19-12-2024")


class _NewAchievementRules(BaseModel):
    """Checks for new records only; older ones may hold verse numbers from before the switch to Warsh."""

    @field_validator("date", check_fields=False)
    @classmethod
    def real_date(cls, value: Optional[str]) -> Optional[str]:
        return checked_text_date(value)

    @model_validator(mode="after")
    def verses_exist(self):
        problem = range_problem(self.from_surah, self.to_surah, self.from_verse, self.to_verse)
        if problem:
            raise ValueError(problem)
        return self


class AchievementCreate(_NewAchievementRules, AchievementBase):
    student_id: Optional[int] = Field(None, gt=0, example=1)


class AchievementBulkCreate(_NewAchievementRules, AchievementBase):
    student_ids: list[int] = Field(..., min_length=1, max_length=10000)
    lecture_id: Optional[int] = Field(None, gt=0)


class AchievementUpdate(PartialUpdate):
    NOT_NULL: ClassVar[tuple[str, ...]] = ("from_surah", "to_surah", "from_verse", "to_verse", "achievement_type")
    from_surah: Optional[int] = Field(None, ge=1, le=114)  # Chapter number 1-114
    to_surah: Optional[int] = Field(None, ge=1, le=114)    # Chapter number 1-114
    from_verse: Optional[int] = Field(None, gt=0)
    to_verse: Optional[int] = Field(None, gt=0)
    note: Optional[str] = None
    achievement_type: Optional[AchievementType] = None
    date: Optional[str] = Field(None, description="Date in DD-MM-YYYY format")

    @field_validator("date")
    @classmethod
    def real_date(cls, value: Optional[str]) -> Optional[str]:
        return checked_text_date(value)


class AchievementResponse(AchievementBase):
    id: int
    student_id: int
    created_at: datetime
    updated_at: Optional[datetime]

    class Config:
        from_attributes = True


class AchievementList(BaseModel):
    achievements: list[AchievementResponse]
    total: int
