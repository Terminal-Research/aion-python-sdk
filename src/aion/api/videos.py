"""Discover video models, submit a generation, and read its status through Aion."""

from __future__ import annotations

import asyncio
import base64
import math
import re
import time
from typing import TYPE_CHECKING, Any, Literal, NotRequired, TypeGuard, TypedDict, cast
from uuid import UUID

import httpx

from aion.core.a2a.files import ConversationFile, media_type_of
from aion.core.exceptions import AionFileValidationError, AionVideoWaitTimeout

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


_JobOrURL = VideoJob | CompletedVideoJob | str


def _url(value: _JobOrURL) -> str:
    return value if isinstance(value, str) else value["polling_url"]


def get_video_status(client: OpenAI, polling_url: _JobOrURL) -> VideoJob:
    """Read a job at its returned polling URL with the current credentials and attribution.

    Args:
        client: A caller-owned Aion client.
        polling_url: The returned job or its absolute polling URL.

    Returns:
        Current status. A terminal failure is a successful read with an error_code.
    """
    with model_callback_errors():
        result = client.get(
            _result_url(_url(polling_url), client.base_url), cast_to=dict[str, Any],
            options={"headers": aion_model_request_headers(), "follow_redirects": False},
        )
    return cast(VideoJob, result)


async def get_video_status_async(client: AsyncOpenAI, polling_url: _JobOrURL) -> VideoJob:
    """Read a job or its polling URL asynchronously. See get_video_status."""
    with model_callback_errors():
        result = await client.get(
            _result_url(_url(polling_url), client.base_url), cast_to=dict[str, Any],
            options={"headers": aion_model_request_headers(), "follow_redirects": False},
        )
    return cast(VideoJob, result)


def _check_wait(timeout: float, poll_interval: float) -> None:
    if not all(math.isfinite(s) and s > 0 for s in (timeout, poll_interval)):
        raise ValueError("timeout and poll_interval must be finite positive seconds")


def _read_budget(timeout: float | httpx.Timeout | None, remaining: float) -> httpx.Timeout:
    """Bound each synchronous I/O operation without relaxing a caller's shorter limit."""
    def limit(value: float | None) -> float:
        return remaining if value is None else min(remaining, value)

    if isinstance(timeout, httpx.Timeout):
        return httpx.Timeout(connect=limit(timeout.connect), read=limit(timeout.read),
                             write=limit(timeout.write), pool=limit(timeout.pool))
    return httpx.Timeout(limit(timeout))


def _remaining(deadline: float, url: str) -> float:
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise AionVideoWaitTimeout(url)
    return seconds


def wait_for_video(
    client: OpenAI, job: _JobOrURL, *, poll_interval: float = 10, timeout: float = 1800,
) -> VideoJob:
    """Poll a submitted video without creating or cancelling a job.

    Args:
        client: A caller-owned Aion client.
        job: A receipt, status, or saved polling URL.
        poll_interval: Seconds between reads.
        timeout: Local waiting budget in seconds, including status reads.

    Returns:
        The terminal job. Inspect status for failure, expiry or cancellation.

    Raises:
        AionVideoWaitTimeout: The budget elapsed. Resume with the exception's polling_url.
        ValueError: An interval or the URL is invalid.
        APIError: The status request failed.
    """
    from openai import APITimeoutError

    url = _result_url(_url(job), client.base_url)
    _check_wait(timeout, poll_interval)
    deadline = time.monotonic() + timeout
    while True:
        budget = _read_budget(client.timeout, _remaining(deadline, url))
        reader = client.with_options(max_retries=0, timeout=budget)
        try:
            status = get_video_status(reader, url)
        except APITimeoutError:
            _remaining(deadline, url)
            raise
        remaining = _remaining(deadline, url)
        if status["status"] not in ("pending", "in_progress"):
            return status
        time.sleep(min(poll_interval, remaining))


async def wait_for_video_async(
    client: AsyncOpenAI, job: _JobOrURL, *, poll_interval: float = 10, timeout: float = 1800,
) -> VideoJob:
    """Wait asynchronously with the same arguments and outcomes as wait_for_video.

    Cancelling the wait stops local polling and leaves the submitted job intact.
    """
    url = _result_url(_url(job), client.base_url)
    _check_wait(timeout, poll_interval)
    reader = client.with_options(max_retries=0)
    timer = asyncio.timeout(timeout)
    try:
        async with timer:
            while True:
                status = await get_video_status_async(reader, url)
                if status["status"] not in ("pending", "in_progress"):
                    return status
                await asyncio.sleep(poll_interval)
    except TimeoutError as error:
        if not timer.expired():
            raise
        raise AionVideoWaitTimeout(url) from error
