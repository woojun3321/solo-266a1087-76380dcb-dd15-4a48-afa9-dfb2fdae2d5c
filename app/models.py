from __future__ import annotations

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, model_validator


class SubmitRequest(BaseModel):
    sha: str = Field(min_length=1, description="Commit SHA (or ref) from the developer's branch")


class ReportRequest(BaseModel):
    item_id: int
    candidate: str = Field(min_length=1, description="Candidate SHA that was tested")
    success: bool
    detail: str | None = None


class ReleaseCommitsRequest(BaseModel):
    """A pair of full release commit SHAs: `old_sha` exclusive, `new_sha` inclusive.

    Common spellings are accepted so release tooling does not have to care
    whether it calls the bounds of the range.
    """

    model_config = ConfigDict(populate_by_name=True)

    old_sha: str | None = Field(
        default=None,
        min_length=1,
        validation_alias=AliasChoices("old_sha", "from_sha", "from", "older_sha", "since", "base", "start"),
    )
    new_sha: str | None = Field(
        default=None,
        min_length=1,
        validation_alias=AliasChoices("new_sha", "to_sha", "to", "newer_sha", "until", "head", "end"),
    )

    @model_validator(mode="after")
    def _require_both_bounds(self) -> "ReleaseCommitsRequest":
        if not self.old_sha or not self.new_sha:
            raise ValueError("both the older (old_sha) and newer (new_sha) release SHA are required")
        return self

    @property
    def bounds(self) -> tuple[str, str]:
        return self.old_sha, self.new_sha  # type: ignore[return-value]
