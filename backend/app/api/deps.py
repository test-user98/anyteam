from typing import Annotated, TypeAlias

from fastapi import Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import get_async_db

DB: TypeAlias = Annotated[AsyncSession, Depends(get_async_db)]
