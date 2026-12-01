"""Question-answering endpoints (SRS 4.4/4.5 / 5.2)."""

from __future__ import annotations

import asyncio
import json
from typing import Annotated

from fastapi import APIRouter, Depends
from fastapi.responses import StreamingResponse

from app.api.deps import PaginationDep, SessionDep, require_permission
from app.core.constants import Permission
from app.db.models.user import User
from app.db.session import AsyncSessionLocal
from app.schemas.common import Page
from app.schemas.query import QueryAnalytics, QueryRead, QueryRequest, QueryStatusRead
from app.services.query_service import QueryService

router = APIRouter(prefix="/query", tags=["query"])

QueryDep = Annotated[User, Depends(require_permission(Permission.QUERY))]


@router.post("", response_model=QueryRead)
async def submit_query(payload: QueryRequest, session: SessionDep, user: QueryDep) -> QueryRead:
    query, conversation_id = await QueryService(session).run(user=user, request=payload)
    read = QueryRead.model_validate(query)
    read.conversation_id = conversation_id
    return read


@router.post("/stream")
async def submit_query_stream(
    payload: QueryRequest, user: QueryDep
) -> StreamingResponse:
    user_id = user.id
    queue: asyncio.Queue[str | None] = asyncio.Queue()

    async def on_token(token: str) -> None:
        await queue.put(f"data: {json.dumps({'token': token})}\n\n")

    async def event_generator():
        task = None
        try:
            async def run_task():
                try:
                    async with AsyncSessionLocal() as stream_session:
                        try:
                            stream_user = await stream_session.get(User, user_id) or user
                            query, conversation_id = await QueryService(stream_session).run(
                                user=stream_user, request=payload, on_token=on_token
                            )
                            read = QueryRead.model_validate(query)
                            read.conversation_id = conversation_id
                            await stream_session.commit()
                        except Exception:
                            await stream_session.rollback()
                            raise
                    await queue.put(
                        f"data: {json.dumps({'result': read.model_dump(mode='json')})}\n\n"
                    )
                except Exception as exc:
                    detail = getattr(exc, "message", None) or str(exc)
                    await queue.put(f"data: {json.dumps({'error': detail})}\n\n")
                finally:
                    await queue.put(None)

            task = asyncio.create_task(run_task())

            while True:
                item = await queue.get()
                if item is None:
                    break
                yield item
        finally:
            if task and not task.done():
                task.cancel()

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("", response_model=Page[QueryRead])
async def list_queries(
    session: SessionDep, user: QueryDep, pagination: PaginationDep
) -> Page[QueryRead]:
    queries, total = await QueryService(session).list_queries(
        user=user, limit=pagination.limit, offset=pagination.offset
    )
    return Page(
        items=[QueryRead.model_validate(query) for query in queries],
        total=total,
        limit=pagination.limit,
        offset=pagination.offset,
    )


@router.get("/analytics", response_model=QueryAnalytics)
async def query_analytics(session: SessionDep, user: QueryDep) -> QueryAnalytics:
    data = await QueryService(session).analytics(user=user)
    return QueryAnalytics.model_validate(data)


@router.get("/{query_id}", response_model=QueryRead)
async def get_query(query_id: str, session: SessionDep, user: QueryDep) -> QueryRead:
    query = await QueryService(session).get_query(query_id, user=user)
    return QueryRead.model_validate(query)


@router.get("/{query_id}/status", response_model=QueryStatusRead)
async def get_query_status(query_id: str, session: SessionDep, user: QueryDep) -> QueryStatusRead:
    query = await QueryService(session).get_query(query_id, user=user)
    return QueryStatusRead.model_validate(query)
