"""
Return a handler for a path.

Reads the routing table from :mod:`picopt.plugins` (the registry) and the
per-handler probed pipeline from ``config.computed.handler_stages`` (populated
by :mod:`picopt.config.handlers` at startup).

Handler-class selection rules for an input :class:`FileFormat` ``ff``:

1. If the user asked for conversion (and either the format is not an archive
   or the caller is asking for a *repack* handler), pick the first handler in
   ``routes_by_format()[ff].convert`` whose pipeline was probed available at
   config time and whose ``OUTPUT_FORMAT_STR`` is in the user's
   ``--convert-to`` set. The pipeline-availability filter is what makes the
   WebP convert chain ``(Img2WebP, PILPack)`` actually fall through to
   ``PILPack`` when the external tools are missing.

2. Otherwise, fall back to the native handler for that FileFormat, again only
   if its pipeline is available. If it isn't, a convert-chain handler that
   writes the input's own format stands in for it, so animated WebP without
   webpmux is still optimized.

3. For repack callers, the chosen handler must additionally have ``CAN_PACK``
   set, replacing the old ``isinstance(handler_cls, PackingContainerHandler |
   PackingArchiveHandler)`` check.
"""

from __future__ import annotations

import os
from typing import TYPE_CHECKING, Any

from loguru import logger

from picopt import plugins as registry
from picopt.archive_stamps import ArchiveStamps
from picopt.exceptions import print_exc_unless_expected
from picopt.plugins.base import (
    ArchiveHandler,
    ContainerHandler,
    Handler,
    ImageHandler,
)
from picopt.walk.detect_format import detect_format

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

    from picopt.config.settings import PicoptSettings
    from picopt.log.reporter import Reporter
    from picopt.path import PathInfo
    from picopt.plugins.base.format import FileFormat
    from picopt.walk.grove import Grove


def _build_archive_stamps(
    path_info: PathInfo, timestamps: Grove | None
) -> ArchiveStamps | None:
    """
    Build the picklable timestamps slice an archive's unpack worker uses.

    Seeds the slice with the tree's serialized stamps (``dump_dict`` —
    the same config-headed mapping treestamps round-trips through disk)
    so member entry-mtime skip checks work in the worker, where the real
    the Grove cannot travel.
    """
    if timestamps is None:
        return None
    try:
        tree = timestamps[path_info.top_path]
    except KeyError:
        return None
    return ArchiveStamps(tree._config, tree.dump_dict())  # noqa: SLF001


def _claimed_format_str(
    config: PicoptSettings, path_info: PathInfo, format_str: str
) -> str | None:
    """Return the enabled format a file's suffix claims, unless its own claims it."""
    suffix = path_info.suffix().lower()
    claimed = registry.suffix_format_strs().get(suffix, frozenset())
    if format_str in claimed:
        return None
    candidates = sorted(claimed & frozenset(config.formats))
    return candidates[0] if candidates else None


def _misnamed_message(file_format: FileFormat, claimed: str) -> str:
    """Say why a misnamed file was skipped and which options would take it."""
    format_str = file_format.format_str
    native, convert_chain = registry.routes_by_format().get(file_format, (None, ()))
    hints: list[str] = []
    if native is not None:
        hints.append(f"-x {format_str} to optimize it")
    if any(claimed == handler.OUTPUT_FORMAT_STR for handler in convert_chain):
        hints.append(f"-x {format_str} -c {claimed} to convert it to {claimed}")
    message = f"skipped because its format is {format_str}, not {claimed}."
    if hints:
        message += f" Add {', or '.join(hints)}."
    return message


def name_key(path_info: PathInfo, path: Path | str) -> str:
    """Return a name for comparing paths the way the filesystem does."""
    key = os.path.normcase(path)
    return key if path_info.is_case_sensitive else key.lower()


def _conversion_path(handler: Handler) -> Path | None:
    """Return the new path a converting handler writes, or None if it keeps it."""
    final_path = handler.final_path
    if isinstance(handler, ContainerHandler):
        # Archives convert in the repack pass, under the repack handler's suffix.
        repack_handler_class = handler.repack_handler_class
        if repack_handler_class and repack_handler_class is not type(handler):
            suffix = repack_handler_class.get_output_suffix(handler.path_info)
            final_path = Handler.compute_final_path(handler.original_path, suffix)
    return final_path if final_path != handler.original_path else None


class HandlerFactory:
    """Handler factory for creating format-appropriate handlers."""

    def __init__(self, config: PicoptSettings, reporter: Reporter) -> None:
        """Initialize with config and reporter."""
        self._config: PicoptSettings = config
        self._reporter: Reporter = reporter
        # Paths that files converted earlier in this run will be written to.
        self._conversion_paths: set[str] = set()

    def _lookup_route(
        self,
        config: PicoptSettings,
        file_format: FileFormat | None,
    ) -> tuple | None:
        if not file_format:
            return None
        if file_format.format_str not in config.formats:
            return None

        routes = registry.routes_by_format()
        entry = routes.get(file_format)
        if entry is None:
            return None
        return entry

    def _pick_handler_class(
        self,
        config: PicoptSettings,
        file_format: FileFormat | None,
        *,
        convert: bool,
        repack: bool = False,
    ) -> type[Handler] | None:
        """Return a handler class for the file format."""
        entry = self._lookup_route(config, file_format)
        if not entry:
            return None
        native, convert_chain = entry
        return registry.pick_route_handler(
            file_format,
            native,
            convert_chain,
            convert=convert,
            repack=repack,
            convert_to=frozenset(config.convert_to or ()),
            handler_stages=config.computed.handler_stages,
        )

    def _get_repack_handler_class(
        self,
        config: PicoptSettings,
        path_info: PathInfo,
        file_format: FileFormat,
        *,
        convert: bool,
    ) -> type[ContainerHandler] | None:
        """Get the repack handler class or None if not configured."""
        repack_handler_class: type[ContainerHandler] | None = None
        try:
            picked = self._pick_handler_class(
                config,
                file_format,
                convert=convert,
                repack=True,
            )
            if picked is not None and issubclass(picked, ContainerHandler):
                repack_handler_class = picked
        except OSError as exc:
            msg = (
                f"getting repack container handler for "
                f"{path_info.full_output_name()}: {exc}"
            )
            logger.warning(msg)
            print_exc_unless_expected(exc)

        if not repack_handler_class and config.verbose > 1 and not config.list_only:
            fmt = str(file_format) if file_format else "unknown"
            msg = (
                f"Skip: ({fmt}) is not an enabled image or container format: "
                f"{path_info.full_output_name()}"
            )
            logger.debug(msg)

        return repack_handler_class

    def _warn_if_misnamed(
        self, config: PicoptSettings, path_info: PathInfo, file_format: FileFormat
    ) -> None:
        """
        Warn about a skipped image whose suffix claims an enabled format.

        An MPO saved as ``IMG.jpeg`` would otherwise be skipped silently,
        though its name says it's a JPEG and JPEG is enabled.
        """
        if file_format.archive or file_format.format_str in config.formats:
            return
        claimed = _claimed_format_str(config, path_info, file_format.format_str)
        if claimed is None:
            return
        name = path_info.full_output_name()
        message = _misnamed_message(file_format, claimed)
        logger.warning(f"{name}: {message}")
        # The summary prints only the message for an archive member.
        if path_info.path is None:
            message = f"{name}: {message}"
        self._reporter.stats.record_warning(path_info.path, message)
        self._reporter.progress.mark_warning()

    def _create_handler_get_class_and_format(
        self, config: PicoptSettings, path_info: PathInfo
    ) -> tuple[FileFormat | None, type[Handler] | None, Mapping[str, Any]]:
        handler_cls: type[Handler] | None = None
        try:
            # Unpack workers pre-detect archive members so the expensive
            # PIL sniff doesn't serialize on this thread.
            detected = path_info.detected
            if detected is None:
                detected = detect_format(path_info, keep_metadata=config.keep_metadata)
            file_format, info = detected
            handler_cls = self._pick_handler_class(
                config,
                file_format,
                convert=path_info.convert,
            )
        except OSError as exc:
            logger.warning(f"{path_info.full_output_name()}: {exc}")
            self._reporter.stats.record_warning(path_info.path, str(exc))
            print_exc_unless_expected(exc)
            file_format = None
            info = {}
        if handler_cls is None and file_format is not None:
            self._warn_if_misnamed(config, path_info, file_format)
        return file_format, handler_cls, info

    def _build_handler(
        self,
        config: PicoptSettings,
        path_info: PathInfo,
        file_format: FileFormat,
        info: Mapping[str, Any],
        timestamps: Grove | None,
        *,
        convert: bool,
    ) -> Handler | None:
        handler_cls = self._pick_handler_class(config, file_format, convert=convert)
        if not handler_cls:
            return None

        kwargs: dict[str, Any] = {}
        if issubclass(handler_cls, ImageHandler):
            kwargs["info"] = info
        if issubclass(handler_cls, ContainerHandler):
            repack_handler_class = self._get_repack_handler_class(
                config, path_info, file_format, convert=convert
            )
            if repack_handler_class:
                kwargs["repack_handler_class"] = repack_handler_class
                if issubclass(handler_cls, ArchiveHandler):
                    kwargs["timestamps"] = _build_archive_stamps(path_info, timestamps)
            else:
                return None

        return handler_cls(
            config,
            path_info,
            input_file_format=file_format,
            **kwargs,
        )

    def _is_conversion_blocked(
        self, handler: Handler, entry_names: set[str] | None
    ) -> bool:
        """
        Claim the path a conversion writes, unless another file has it.

        Converting ``logo.png`` beside ``logo.webp`` would replace
        ``logo.webp``, and ``icon.gif`` and ``icon.png`` would both become
        ``icon.webp``. The first file in walk order gets the name. Archive
        members check ``entry_names``, the container's member names plus
        the names its converted members claimed.
        """
        conversion_path = _conversion_path(handler)
        if conversion_path is None:
            return False
        path_info = handler.path_info
        key = name_key(path_info, conversion_path)
        if path_info.path is None:
            claimed = entry_names if entry_names is not None else set()
            blocked = key in claimed
        else:
            claimed = self._conversion_paths
            blocked = key in claimed or os.path.lexists(conversion_path)
        if blocked:
            name = path_info.full_output_name()
            message = f"not converted, it would overwrite {conversion_path.name}."
            logger.warning(f"{name}: {message}")
            if path_info.path is None:
                message = f"{name}: {message}"
            self._reporter.stats.record_warning(path_info.path, message)
            self._reporter.progress.mark_warning()
        else:
            claimed.add(key)
        return blocked

    def create_handler(
        self,
        path_info: PathInfo,
        timestamps: Grove | None = None,
        settings: PicoptSettings | None = None,
        entry_names: set[str] | None = None,
    ) -> Handler | None:
        """
        Return a handler for the image format.

        ``settings`` carries a directory's resolved ``.picopt.yaml``
        configuration; the handler is constructed with it so per-directory
        options travel into workers and archive members. ``entry_names``
        holds the :func:`name_key` of every member of an archive member's
        container, so a conversion can't overwrite one.
        """
        if path_info.noop:
            return None

        config = settings or self._config
        file_format, handler_cls, info = self._create_handler_get_class_and_format(
            config, path_info
        )

        if not handler_cls or not file_format:
            return None

        handler = self._build_handler(
            config, path_info, file_format, info, timestamps, convert=path_info.convert
        )
        if handler and self._is_conversion_blocked(handler, entry_names):
            # Optimize it in its own format instead, as without --convert-to.
            handler = self._build_handler(
                config, path_info, file_format, info, timestamps, convert=False
            )
        return handler

    @staticmethod
    def create_repack_handler(
        config: PicoptSettings,
        unpack_handler: ContainerHandler,
    ) -> ContainerHandler:
        """Return a handler to repack the container using the optimized contents."""
        repack_handler_class: type[ContainerHandler] | None = (
            unpack_handler.repack_handler_class
        )
        if not repack_handler_class or (
            unpack_handler.__class__ is repack_handler_class and unpack_handler.CAN_PACK
        ):
            return unpack_handler
        return repack_handler_class(
            config,
            unpack_handler.path_info,
            input_file_format=repack_handler_class.OUTPUT_FILE_FORMAT,
            comment=unpack_handler.comment,
            optimized_contents=unpack_handler.get_optimized_contents(),
        )
