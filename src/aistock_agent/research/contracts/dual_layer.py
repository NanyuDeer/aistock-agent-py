"""播报双层输出契约（P1）：display_report + podcast_brief。"""

from pydantic import Field

from .artifact import ArtifactEnvelope


class DualLayerScript(ArtifactEnvelope):
    """播报是投影，不新增 judgment；parent 指向应被解释的上游判断。"""

    display_report: str = Field(min_length=1)
    podcast_brief: str = Field(min_length=1)
    audio_path: str | None = None
