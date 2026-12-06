from typing import Any, Literal, Optional
from pydantic import BaseModel, Field


class NotebookSummary(BaseModel):
    id: str = Field(..., description="Google Drive file ID")
    name: str = Field(..., description="Notebook file name")
    modified_time: str = Field(..., description="ISO-8601 modifiedTime from Drive API v3")
    mime_type: str = Field(..., description="MIME type from Drive API v3")


class NotebookListResponse(BaseModel):
    notebooks: list[NotebookSummary] = Field(default_factory=list)
    total: int = Field(default=0, ge=0)


class NotebookCell(BaseModel):
    id: str = Field(..., description="Cell identifier")
    cell_type: Literal["code", "markdown", "raw"] = Field(..., description="Jupyter cell type")
    source: str = Field(default="", description="Joined cell source text")
    execution_count: Optional[int] = Field(default=None)
    outputs: list[dict[str, Any]] = Field(default_factory=list)


class NotebookContentResponse(BaseModel):
    id: str
    name: str
    modified_time: str
    cells: list[NotebookCell] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)
    raw_json: dict[str, Any] = Field(default_factory=dict)
