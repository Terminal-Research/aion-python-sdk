"""Discover video models, submit a generation, and read its status through Aion."""

from __future__ import annotations

import base64
import re
from uuid import UUID
from typing import TYPE_CHECKING, Any, Literal, NotRequired, TypeGuard, TypedDict, cast

from aion.core.a2a.files import ConversationFile, media_type_of
from aion.core.exceptions import AionFileValidationError

from ._model_files import file_uuid
from .callback_errors import model_callback_errors
from .model_media import _result_url
from .model_service_client import aion_model_request_headers

if TYPE_CHECKING:
    from openai import AsyncOpenAI, OpenAI


class VideoModality(TypedDict):
    """One published input type and its model-specific restrictions."""

    type: str
    supported_inputs: NotRequired[Any]


class VideoPrice(TypedDict):
    """One catalog rate in Aion credits per unit of a video component."""

    category: str
    billable: str
    unit: str
    credits: float
    variant: NotRequired[str | None]
    endpoint: NotRequired[str | None]


class VideoProviderOptions(TypedDict, total=False):
    """Routing and model-specific parameters keyed by provider slug."""

    only: list[str]
    order: list[str]
    ignore: list[str]
    data_collection: Literal["allow", "deny"]
    zdr: Literal[False]
    options: dict[str, dict[str, Any]]


class VideoModel(TypedDict):
    """Video generation controls and prices in Aion credits per billable unit."""

    id: str
    name: str
    description: str
    input_modalities: list[VideoModality]
    required_input_modalities: NotRequired[list[str] | None]
    supported_frame_images: NotRequired[list[str] | None]
    supported_durations: NotRequired[list[int] | None]
    supported_resolutions: NotRequired[list[str] | None]
    supported_aspect_ratios: NotRequired[list[str] | None]
    supported_sizes: NotRequired[list[str] | None]
    generate_audio: NotRequired[bool | None]
    seed: NotRequired[bool | None]
    allowed_passthrough_parameters: NotRequired[list[str] | None]
    prices: list[VideoPrice]


class FileImage(TypedDict):
    """An Aion image file. Omit versionId to select its latest revision."""

    fileId: str
    versionId: NotRequired[str]


class _URL(TypedDict):
    url: str


class ImageReference(TypedDict):
    """An HTTPS image or an inline base64 image data URL."""

    type: Literal["image_url"]
    image_url: _URL


class AudioReference(TypedDict):
    """A hosted audio reference."""

    type: Literal["audio_url"]
    audio_url: _URL


class VideoReference(TypedDict):
    """A hosted video reference."""

    type: Literal["video_url"]
    video_url: _URL


class FileFrame(FileImage):
    """An Aion file used in a frame role from the video model catalog."""

    frame_type: str


class URLFrame(ImageReference):
    """An image URL used in a frame role from the video model catalog."""

    frame_type: str


def video_file_reference(
    file: ConversationFile | UUID | str, *, version_id: UUID | str | None = None,
) -> FileImage | ImageReference:
    """Build one image for input_references without fetching the attachment.

    Args:
        file: An Aion file ID, a stored attachment, or an image with loaded bytes.
        version_id: Revision for a file ID. Omit to select the latest revision.

    Returns:
        A file reference or an inline image data URL. Stored attachments keep
        their exact revision, including when the content is already loaded.

    Raises:
        AionFileValidationError: An ID, revision or image source is invalid.
    """
    if isinstance(file, ConversationFile):
        if version_id is not None:
            raise AionFileValidationError("Supply version_id only with a file ID")
        mime = media_type_of(file.part).partition(";")[0].strip().lower()
        stored = file.stored
        # Files checks the stored revision when the part supplies no type.
        unknown = stored is not None and mime == "application/octet-stream"
        if not unknown and not re.fullmatch(r"image/[a-z0-9.+-]+", mime):
            raise AionFileValidationError("Video file inputs must be images")
        if stored:
            file, version_id = stored.file_id, stored.version_id
        else:
            if not file.content:
                raise AionFileValidationError("Read the image first or supply an Aion file ID")
            data = base64.b64encode(file.content).decode("ascii")
            return {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{data}"}}
    result = FileImage(fileId=file_uuid(file, "file_id"))
    if version_id is not None:
        result["versionId"] = file_uuid(version_id, "version_id")
    return result


def video_file_frame(
    file: ConversationFile | UUID | str, *, frame_type: str, version_id: UUID | str | None = None,
) -> FileFrame | URLFrame:
    """Build an image for a role in the model's supported_frame_images.

    Args:
        file: Aion file ID or conversation image, as for video_file_reference.
        frame_type: Catalog role such as first_frame.
        version_id: Optional exact revision for a file ID.

    Returns:
        A frame for the frame_images array.

    Raises:
        AionFileValidationError: The role is empty or the image source is invalid.
    """
    if not frame_type.strip():
        raise AionFileValidationError("A frame_type is required")
    image = video_file_reference(file, version_id=version_id)
    return cast(FileFrame | URLFrame, {**image, "frame_type": frame_type})


class VideoRequest(TypedDict):
    """Generation inputs and controls in the JSON shape accepted by Aion."""

    model: str
    prompt: NotRequired[str]
    frame_images: NotRequired[list[FileFrame | URLFrame]]
    input_references: NotRequired[list[FileImage | ImageReference | AudioReference | VideoReference]]
    duration: NotRequired[int]
    aspect_ratio: NotRequired[str]
    resolution: NotRequired[str]
    size: NotRequired[str]
    generate_audio: NotRequired[bool]
    seed: NotRequired[int]
    provider: NotRequired[VideoProviderOptions]


class VideoUsage(TypedDict):
    """Settled cost for this generation, in Aion credits."""

    cost: float


class _JobLinks(TypedDict):
    id: str
    polling_url: str
    urls: NotRequired[list[str]]
    expires_at: NotRequired[int]
    usage: NotRequired[VideoUsage]


class VideoJob(_JobLinks):
    """Aion job receipt or status, with optional percentage progress and indexed output URLs."""

    status: Literal["pending", "in_progress", "completed", "failed", "expired", "cancelled"]
    status_detail: NotRequired[str]
    progress: NotRequired[float]
    error_code: NotRequired[str]
    error: NotRequired[str]
    unsigned_urls: NotRequired[list[str]]


class CompletedVideoJob(_JobLinks):
    """A successful job with protected clips and optional matching share links."""

    status: Literal["completed"]
    unsigned_urls: list[str]


def is_video_completed(job: VideoJob) -> TypeGuard[CompletedVideoJob]:
    """Narrow a job to a completed result with at least one protected clip.

    Args:
        job: A submission receipt or status read.

    Returns:
        True when an output can be selected by index. Share links remain optional.
    """
    return job["status"] == "completed" and bool(job.get("unsigned_urls"))


def list_video_models(client: OpenAI) -> list[VideoModel]:
    """List models that can generate video, including supported inputs and credit rates."""
    with model_callback_errors():
        catalog = client.get(
            "/videos/models", cast_to=dict[str, Any], options={"headers": aion_model_request_headers()},
        )
    return cast(list[VideoModel], catalog["data"])


async def list_video_models_async(client: AsyncOpenAI) -> list[VideoModel]:
    """List generation models asynchronously with the same catalog fields."""
    with model_callback_errors():
        catalog = await client.get(
            "/videos/models", cast_to=dict[str, Any], options={"headers": aion_model_request_headers()},
        )
    return cast(list[VideoModel], catalog["data"])


def submit_video(client: OpenAI, request: VideoRequest) -> VideoJob:
    """Submit one paid generation with the current usage attribution.

    Args:
        client: A caller-owned, Aion-configured OpenAI client.
        request: The selected model, its supported inputs, and optional controls.

    Returns:
        The Aion job ID, status, and polling URL. Each submission is independent.

    Raises:
        APIError: The request failed. A disconnected or ambiguous submission
            might already have incurred a charge.
    """
    with model_callback_errors():
        result = client.with_options(max_retries=0).post(
            "/videos", cast_to=dict[str, Any], body=request,
            options={"headers": aion_model_request_headers(), "follow_redirects": False},
        )
    return cast(VideoJob, result)


async def submit_video_async(client: AsyncOpenAI, request: VideoRequest) -> VideoJob:
    """Submit one independent paid generation asynchronously and return its Aion receipt."""
    with model_callback_errors():
        result = await client.with_options(max_retries=0).post(
            "/videos", cast_to=dict[str, Any], body=request,
            options={"headers": aion_model_request_headers(), "follow_redirects": False},
        )
    return cast(VideoJob, result)


def get_video_status(client: OpenAI, polling_url: str) -> VideoJob:
    """Read a job at its returned polling URL with the current credentials and attribution.

    A terminal job failure is a successful read. Inspect its status and error_code.
    """
    with model_callback_errors():
        result = client.get(
            _result_url(polling_url, client.base_url), cast_to=dict[str, Any],
            options={"headers": aion_model_request_headers(), "follow_redirects": False},
        )
    return cast(VideoJob, result)


async def get_video_status_async(client: AsyncOpenAI, polling_url: str) -> VideoJob:
    """Read the current status and any output links without blocking the event loop."""
    with model_callback_errors():
        result = await client.get(
            _result_url(polling_url, client.base_url), cast_to=dict[str, Any],
            options={"headers": aion_model_request_headers(), "follow_redirects": False},
        )
    return cast(VideoJob, result)
