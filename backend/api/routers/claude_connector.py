"""Settings API for the Claude connector (loopback / administrator only).

The connector itself is served by ``services.claude_connector`` on its own
listener; these routes only let the desktop UI switch it on and off, rotate
its secret URL and choose the Drive destination for rendered audio.
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from api.dependencies import require_admin
from core.browser_guard import reject_cross_site_get
from services import claude_connector, drive_upload

logger = logging.getLogger("omnivoice.claude_connector")

router = APIRouter(
    prefix="/api/connector",
    tags=["claude-connector"],
    dependencies=[Depends(require_admin)],
)


class _DriveBody(BaseModel):
    drive_root: str | None = Field(default=None, max_length=470)


@router.get("/state", dependencies=[Depends(reject_cross_site_get)])
async def connector_state():
    return await claude_connector.state()


@router.post("/enable")
async def connector_enable(request: Request):
    try:
        return await claude_connector.enable(request.app)
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/disable")
async def connector_disable(request: Request):
    return await claude_connector.disable(request.app)


@router.post("/rotate")
async def connector_rotate(request: Request):
    return await claude_connector.rotate(request.app)


@router.put("/drive")
async def connector_drive(body: _DriveBody):
    if drive_upload.root_from_env():
        raise HTTPException(
            status_code=409,
            detail=f"The Drive destination is set by {drive_upload.ENV_ROOT}; change it there.",
        )
    try:
        drive_upload.set_root(body.drive_root)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return await claude_connector.state()


@router.post("/drive/check")
async def connector_drive_check():
    try:
        return await drive_upload.check()
    except drive_upload.DriveError as exc:
        return {"ok": False, "error": str(exc)}
