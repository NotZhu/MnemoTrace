"""查询当前认证账号。"""

from fastapi import APIRouter, Response
from pydantic import BaseModel

from ..auth import OwnerDependency
from ..errors import problem_responses

router = APIRouter(tags=["identity"], responses=problem_responses(401, 503))


class AccountResponse(BaseModel):
    """当前凭据所属的账号。"""

    owner_id: str


@router.get(
    "/me",
    operation_id="getCurrentAccount",
    responses={200: {"headers": {"Cache-Control": {"schema": {"type": "string"}}}}},
)
async def get_current_account(
    response: Response, owner_id: OwnerDependency
) -> AccountResponse:
    """返回当前凭据所属的稳定账号标识。"""
    response.headers["Cache-Control"] = "no-store"
    return AccountResponse(owner_id=owner_id)
