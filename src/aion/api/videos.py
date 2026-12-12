"""Discover video models, submit a generation, and read its status through Aion."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Literal, NotRequired, TypedDict, cast

from .callback_errors import model_callback_errors
from .model_media import _result_url
from .model_service_client import aion_model_request_headers

if TYPE_CHECKING:
    from openai import AsyncOpenAI, OpenAI


class VideoModality(TypedDict):
    """One published input type and its model-specific restrictions."""

    type: str
    supported_inputs: NotRequired[Any]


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
    prices: list[dict[str, Any]]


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
    provider: NotRequired[dict[str, Any]]


class VideoUsage(TypedDict):
    """Settled cost for this generation, in Aion credits."""

    cost: float


class VideoJob(TypedDict):
    """Aion job receipt or status, with optional percentage progress and indexed output URLs."""

    id: str
    polling_url: str
    status: Literal["pending", "in_progress", "completed", "failed", "expired", "cancelled"]
    status_detail: NotRequired[str]
    progress: NotRequired[float]
    error_code: NotRequired[str]
    error: NotRequired[str]
    unsigned_urls: NotRequired[list[str]]
    urls: NotRequired[list[str]]
    expires_at: NotRequired[int]
    usage: NotRequired[VideoUsage]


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
