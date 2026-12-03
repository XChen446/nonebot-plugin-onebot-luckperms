from pydantic import BaseModel, Field


class OBLPConfig(BaseModel):
    """Connection to the sole official LuckPerms REST backend."""

    oblp_rest_url: str = "http://127.0.0.1:8080"
    oblp_rest_api_key: str = Field(default="", repr=False)
    oblp_request_timeout: float = Field(default=10.0, gt=0, le=120)
    oblp_context_timeout: float = Field(default=5.0, gt=0, le=120)
    oblp_editor_bridge_url: str = ""
    oblp_editor_bridge_key: str = Field(default="", repr=False)
    oblp_editor_timeout: float = Field(default=30.0, gt=0, le=120)
