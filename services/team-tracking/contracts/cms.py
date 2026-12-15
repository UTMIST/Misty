from datetime import datetime
from typing import Annotated, Literal, get_args
from uuid import UUID

from pydantic import BaseModel, ConfigDict, StringConstraints

from contracts.types import DirectoryBase


CmsRoleId = Annotated[str, StringConstraints(pattern=r"^[a-z0-9]+(-[a-z0-9]+)*$", max_length=64)]
WebsiteCmsRoleId = Literal[
    "analytics",
    "careers",
    "content-sections",
    "engineering-page",
    "events",
    "media",
    "partners",
    "people",
    "posts",
    "site-settings",
    "startups",
    "website-pages",
]
WEBSITE_CMS_ROLE_IDS = frozenset(get_args(WebsiteCmsRoleId))
CmsTeamSlug = Annotated[str, StringConstraints(pattern=r"^[a-z0-9_.]+$")]


class CmsRole(DirectoryBase):
    id: CmsRoleId
    team_id: UUID


class CmsRoleOwner(BaseModel):
    model_config = ConfigDict(extra="forbid")
    team_slug: CmsTeamSlug


class CmsGrant(DirectoryBase):
    id: UUID
    person_id: UUID
    role_id: CmsRoleId
    granted_by_person_id: UUID
    revoked_at: datetime | None = None
    revoked_by_person_id: UUID | None = None


class CmsAccessChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    requester_id: UUID
    person_id: UUID
    role_id: WebsiteCmsRoleId


class CmsAccess(BaseModel):
    model_config = ConfigDict(extra="forbid")
    active: bool
    roles: list[CmsRoleId]


class CmsRoleExists(ValueError):
    """The role ID is already registered."""


class CmsAccessForbidden(ValueError):
    """The attested requester cannot manage this role."""


class CmsAccessNotFound(ValueError):
    """The target or role is missing or ineligible for this operation."""
