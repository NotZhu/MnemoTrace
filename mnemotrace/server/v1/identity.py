"""查询当前认证账号并管理默认空间。"""

from fastapi import APIRouter, Depends, Response
from pydantic import BaseModel, ConfigDict

from ...domain.ids import SpaceId
from ..auth import AuthorizedStorage, OwnerDependency
from ..dependencies import require_json
from ..errors import problem_responses
from ..schemas.common import ResourceId

router = APIRouter(tags=["identity"], responses=problem_responses(401, 503))
_NO_STORE = {"headers": {"Cache-Control": {"schema": {"type": "string"}}}}


class AccountResponse(BaseModel):
    """当前凭据所属的账号。"""

    owner_id: str
    default_space_id: ResourceId


class AccountPatch(BaseModel):
    """更新当前账号的默认空间。"""

    model_config = ConfigDict(extra="forbid")
    default_space_id: ResourceId


@router.get(
    "/me",
    operation_id="getCurrentAccount",
    responses={200: _NO_STORE},
)
async def get_current_account(
    response: Response, owner_id: OwnerDependency, storage: AuthorizedStorage
) -> AccountResponse:
    """返回当前账号及其默认空间。"""
    response.headers["Cache-Control"] = "no-store"
    return AccountResponse(
        owner_id=owner_id, default_space_id=(await storage.default_space_id()).value
    )


@router.patch(
    "/me",
    operation_id="updateCurrentAccount",
    dependencies=[Depends(require_json)],
    responses={200: _NO_STORE, **problem_responses(404, 415, 422)},
)
async def update_current_account(
    body: AccountPatch,
    response: Response,
    owner_id: OwnerDependency,
    storage: AuthorizedStorage,
) -> AccountResponse:
    """将账号内指定空间设为默认，并返回已提交的账号设置。"""
    await storage.set_default_space(SpaceId(body.default_space_id))
    response.headers["Cache-Control"] = "no-store"
    return AccountResponse(owner_id=owner_id, default_space_id=body.default_space_id)
