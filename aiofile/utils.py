import asyncio
import codecs
import collections.abc
import io
from abc import ABC, abstractmethod
from pathlib import Path
from types import MappingProxyType
from typing import Any, Generator, Generic, Optional, Tuple, TypeVar, Union

from .aio import AIOFile, FileIOType


_UTF8 = ("utf-8", "UTF-8", "utf8", "UTF8")

ENCODING_MAP = MappingProxyType({
    "utf-8": 4,
    "utf-16": 8,
    "UTF-8": 4,
    "UTF-16": 8,
})


def _decode_utf8(data: memoryview, size: int) -> tuple[int, str]:
    end = min(size, len(data))
    if 0 < end < len(data) and data[end - 1] >= 0x80:
        # Complete the last character without consuming the next one.
        start = end - 1
        while start and end - start < 4 and data[start] & 0xC0 == 0x80:
            start -= 1
        lead = data[start]
        width = 4 if lead >= 0xF0 else 3 if lead >= 0xE0 else 2
        end = min(len(data), max(end, start + width))
    return end, str(data[:end], "utf-8")


async def unicode_reader(
    afp: AIOFile, chunk_size: int, offset: int, encoding: str = "utf-8",
) -> Tuple[int, str]:

    if chunk_size < 0:
        chunk_bytes = await afp.read_bytes(-1, offset)
        return len(chunk_bytes), chunk_bytes.decode(encoding=encoding)

    if encoding in _UTF8 and chunk_size > 0:
        # A UTF-8 character can need up to three more bytes.
        data = await afp.read_bytes(chunk_size + 3, offset)
        return _decode_utf8(memoryview(data), chunk_size)

    last_error = None
    for retry in range(ENCODING_MAP.get(encoding, 4)):
        chunk_bytes = await afp.read_bytes(chunk_size + retry, offset)
        try:
            chunk = chunk_bytes.decode(encoding=encoding)
            break
        except UnicodeDecodeError as e:
            last_error = e
    else:
        raise last_error    # type: ignore

    chunk_size = len(chunk_bytes)

    return chunk_size, chunk


class _TextReader:
    """Keep byte positions when decoding changes the length of the text."""

    def __init__(self, file: AIOFile, offset: int, chunk_size: int):
        self.file = file
        self.offset = self._end = offset
        self._size = chunk_size
        self._decoder = codecs.getincrementaldecoder(file.encoding)(file.errors)
        self._chars: collections.abc.Iterator[tuple[str, int]] = iter(())
        self._pending: tuple[str, int] | None = None

    def _decode(self, data: bytes) -> collections.abc.Iterator[tuple[str, int]]:
        if not data:
            for char in self._decoder.decode(b"", final=True):
                yield char, self._end
            return
        if data.isascii() and self.file.encoding in _UTF8 and not (
            self._decoder.getstate()[0]
        ):
            for char in data.decode():
                self._end += 1
                yield char, self._end
            return
        for index in range(len(data)):
            self._end += 1
            for char in self._decoder.decode(data[index:index + 1]):
                yield char, self._end

    async def read(
        self, size: int = -1, sep: str | None = None, *, chunk: bool = False,
    ) -> str:
        result: list[str] = []
        start = self.offset
        eof = False
        while size < 0 or len(result) < size:
            item = self._pending or next(self._chars, None)
            self._pending = None
            if item is None and not eof:
                data = await self.file.read_bytes(self._size, self._end)
                eof = not data
                self._chars = self._decode(data)
                continue
            if item is None:
                self.offset = self._end
                break
            char, end = item
            if char == "\r" and (self.file.newline is None or sep == ""):
                if self.file.newline is None or size != len(result) + 1:
                    following = next(self._chars, None)
                    while following is None and not eof:
                        data = await self.file.read_bytes(self._size, self._end)
                        eof = not data
                        self._chars = self._decode(data)
                        following = next(self._chars, None)
                    if following and following[0] == "\n":
                        if self.file.newline is not None:
                            result.append("\r")
                        char, end = following
                    else:
                        self._pending = following
                if self.file.newline is None:
                    char = "\n"
            result.append(char)
            self.offset = end
            if sep == "" and char in "\r\n":
                break
            if sep and char == sep[-1] and "".join(result[-len(sep):]) == sep:
                break
            if chunk and self._size > 0 and end - start >= self._size:
                break
        return "".join(result)


class Reader(collections.abc.AsyncIterable):
    __slots__ = (
        "_chunk_size", "__offset", "file", "__lock", "encoding", "_text",
    )

    CHUNK_SIZE = 32 * 1024

    def __init__(
        self, aio_file: AIOFile, offset: int = 0,
        chunk_size: int = CHUNK_SIZE,
    ):

        self.__lock = asyncio.Lock()
        self.__offset = int(offset)

        self._chunk_size = int(chunk_size)
        self.file = aio_file
        self.encoding = self.file.encoding
        self._text = None
        if not aio_file.mode.binary and (
            aio_file.errors != "strict" or aio_file.newline is None
        ):
            self._text = _TextReader(aio_file, self.__offset, self._chunk_size)

    async def read_chunk(self) -> Union[str, bytes]:
        async with self.__lock:
            if self._text is not None:
                return await self._text.read(chunk=True)
            if self.file.mode.binary:
                chunk = await self.file.read_bytes(
                    self._chunk_size, self.__offset,
                )   # type: Union[str, bytes]
                chunk_size = len(chunk)
            else:
                chunk_size, chunk = await unicode_reader(
                    self.file, self._chunk_size, self.__offset,
                    encoding=self.encoding,
                )
        self.__offset += chunk_size
        return chunk

    async def __anext__(self) -> Union[str, bytes]:
        chunk = await self.read_chunk()

        if not chunk:
            raise StopAsyncIteration(chunk)

        return chunk

    def __aiter__(self) -> "Reader":
        return self


class Writer:
    __slots__ = "__chunk_size", "__offset", "__aio_file", "__lock"

    def __init__(self, aio_file: AIOFile, offset: int = 0):
        self.__offset = int(offset)
        self.__aio_file = aio_file
        self.__lock = asyncio.Lock()

    async def __call__(self, data: Union[str, bytes]) -> None:
        async with self.__lock:
            if isinstance(data, str):
                data = self.__aio_file.encode_bytes(data)

            await self.__aio_file.write_bytes(data, self.__offset)
            self.__offset += len(data)


class LineReader(collections.abc.AsyncIterable):
    CHUNK_SIZE = 4192

    def __init__(
        self, aio_file: AIOFile, offset: int = 0,
        chunk_size: int = CHUNK_SIZE, line_sep: str | None = None,
    ):
        self._file = aio_file
        self._binary = aio_file.mode.binary
        self._lock = asyncio.Lock()
        if line_sep is None:
            line_sep = "\n" if self._binary else aio_file.newline or ""
        self._offset = int(offset)
        self._chunk_size = int(chunk_size)
        self._buffer = io.BytesIO()
        self._parts: list[bytes] = []
        self._reader = None
        self.linesep: Any = (
            aio_file.encode_bytes(line_sep) if self._binary else line_sep
        )
        self._text = None
        if not self._binary and (
            aio_file.newline != "\n" or aio_file.errors != "strict"
        ):
            self._text = _TextReader(aio_file, offset, chunk_size)
        elif line_sep != "\n" or (
            not self._binary and aio_file.encoding not in _UTF8
        ):
            self._reader = Reader(
                aio_file, chunk_size=chunk_size, offset=offset,
            )
            self._tail: Any = self.linesep[:0]

    async def _readline_bytes(self) -> bytes:
        line = self._buffer.readline()
        if line.endswith(b"\n"):
            return line

        async with self._lock:
            # Another reader can fill the buffer while we wait for the lock.
            if not line:
                line = self._buffer.readline()
            while not line.endswith(b"\n"):
                if line:
                    self._parts.append(line)
                data = await self._file.read_bytes(
                    self._chunk_size, self._offset,
                )
                if not data:
                    line = b""
                    break
                self._offset += len(data)
                self._buffer = io.BytesIO(data)
                line = self._buffer.readline()

            if not self._parts:
                return line
            self._parts.append(line)
            result = b"".join(self._parts)
            self._parts.clear()
            return result

    async def readline(self) -> Union[str, bytes]:
        if self._text is not None:
            async with self._lock:
                return await self._text.read(sep=self.linesep)
        if self._reader is not None:
            async with self._lock:
                return await self._read_with_separator(self._reader)

        line = await self._readline_bytes()
        return line if self._binary else line.decode()

    async def _read_with_separator(self, reader: Reader) -> Union[str, bytes]:
        parts = []
        empty = self.linesep[:0]
        keep = max(0, len(self.linesep) - 1)
        while (index := self._tail.find(self.linesep)) < 0:
            # Keep a possible separator prefix for the next chunk.
            split = max(0, len(self._tail) - keep)
            chunk = await reader.read_chunk()
            if not chunk:
                parts.append(self._tail)
                self._tail = empty
                return empty.join(parts)
            parts.append(self._tail[:split])
            self._tail = self._tail[split:] + chunk
        end = index + len(self.linesep)
        parts.append(self._tail[:end])
        self._tail = self._tail[end:]
        return empty.join(parts)

    async def __anext__(self) -> Union[bytes, str]:
        line = await self.readline()

        if not line:
            raise StopAsyncIteration(line)

        return line

    def __aiter__(self) -> "LineReader":
        return self


class FileIOWrapperBase(ABC):
    _READLINE_CHUNK_SIZE = LineReader.CHUNK_SIZE

    def __init__(self, afp: AIOFile, *, offset: int = 0):
        self._offset = offset
        self._lock = asyncio.Lock()
        self.file = afp
        self._lines: LineReader | None = None
        self._append_offset_initialized = not self.file.mode.appending

    async def _initialize_append_offset(self) -> None:
        if not self._append_offset_initialized:
            self._offset = (await self.file.stat()).st_size
            self._append_offset_initialized = True

    async def _open(self) -> "FileIOWrapperBase":
        opened = await self.file.open()
        try:
            await self._initialize_append_offset()
        except BaseException as error:
            if opened is not None:
                await self.file._complete_cleanup(
                    self.file.close(),
                    cancellation=(
                        error if isinstance(error, asyncio.CancelledError)
                        else None
                    ),
                )
            raise
        return self

    @abstractmethod
    async def read(self, length: int = -1) -> Any:
        raise NotImplementedError

    @abstractmethod
    async def write(self, data: Any) -> int:
        raise NotImplementedError

    @abstractmethod
    async def readline(
        self, size: int = -1, newline: Any = ...,
    ) -> Union[str, bytes]:
        raise NotImplementedError

    async def _readline_bytes(self) -> bytes:
        reader = self._lines or LineReader(
            self.file, self._offset, self._READLINE_CHUNK_SIZE,
        )
        # Discard partial data if the read fails or the caller cancels it.
        self._lines = None
        line = await reader._readline_bytes()
        self._lines = reader
        return line

    def seek(self, offset: int) -> None:
        self._lines = None
        self._offset = offset
        self._append_offset_initialized = True

    def tell(self) -> int:
        return self._offset

    @property
    def closed(self) -> bool:
        return self.file.closed

    async def flush(self, sync_metadata: bool = False) -> None:
        if sync_metadata:
            await self.file.fsync()
        else:
            await self.file.fdsync()

    async def close(self) -> None:
        self._lines = None
        await self.file.close()

    def __await__(self) -> Generator[None, None, "FileIOWrapperBase"]:
        return (yield from self._open().__await__())

    async def __aenter__(self) -> "FileIOWrapperBase":
        return await self._open()

    async def __aexit__(self, *_: Any) -> None:
        await self.close()

    def __aiter__(self) -> LineReader:
        return LineReader(self.file)

    def iter_chunked(self, chunk_size: int = Reader.CHUNK_SIZE) -> Reader:
        return Reader(self.file, chunk_size=chunk_size, offset=self._offset)


class BinaryFileWrapper(FileIOWrapperBase):
    def __init__(self, afp: AIOFile):
        if not afp.mode.binary:
            raise ValueError("Expected file in binary mode")
        super().__init__(afp)

    async def __read(self, length: int) -> bytes:
        await self._initialize_append_offset()
        data = await self.file.read_bytes(length, self._offset)
        self._offset += len(data)
        return data

    async def read(self, length: int = -1) -> bytes:
        async with self._lock:
            self._lines = None
            return await self.__read(length)

    async def write(self, data: bytes) -> int:
        async with self._lock:
            await self._initialize_append_offset()
            self._lines = None
            operation = self.file.write_bytes(data, self._offset)
            self._offset += len(data)
        await operation
        return len(data)

    async def readline(self, size: int = -1, newline: bytes = b"\n") -> bytes:
        async with self._lock:
            await self._initialize_append_offset()
            if size < 0 and newline == b"\n":
                line = await self._readline_bytes()
                self._offset += len(line)
                return line
            self._lines = None
            offset = self._offset
            with io.BytesIO() as fp:
                while size < 0 or fp.tell() < size:
                    length = self._READLINE_CHUNK_SIZE
                    if size >= 0:
                        length = min(length, size - fp.tell())
                    chunk = await self.__read(length)
                    if not chunk:
                        break
                    fp.write(chunk)
                    if newline in chunk:
                        break

                fp.seek(0)
                line = fp.readline()
                self._offset = offset + fp.tell()
                return line


class TextFileWrapper(FileIOWrapperBase):
    def __init__(self, afp: AIOFile):
        if afp.mode.binary:
            raise ValueError("Expected file in text mode")
        super().__init__(afp)
        self.encoding = self.file.encoding
        self.errors = afp.errors
        self._text: _TextReader | None = None

    async def _read_text(self, size: int, sep: str | None = None) -> str:
        reader = self._text or _TextReader(
            self.file, self._offset, self._READLINE_CHUNK_SIZE,
        )
        self._text = None
        text = await reader.read(size, sep)
        self._offset = reader.offset
        self._text = reader
        return text

    def seek(self, offset: int) -> None:
        self._text = None
        super().seek(offset)

    async def __read(self, length: int) -> str:
        await self._initialize_append_offset()
        offset = self._offset
        if length < 0 and self._text is None:
            data = await self.file.read_bytes(-1, offset)
            text = self.file.decode_bytes(data)
            self._offset += len(data)
            return text

        if self._text or self.errors != "strict" or self.file.newline is None:
            return await self._read_text(length)

        if self.encoding in _UTF8:
            remaining = length
            parts = []
            while remaining:
                size = min(length, 4 * remaining)
                data = await self.file.read_bytes(size + 3, offset)
                if not data:
                    break
                view = memoryview(data)
                while remaining and size > 0 and view:
                    used, part = _decode_utf8(view, min(remaining, size))
                    parts.append(part)
                    remaining -= len(part)
                    offset += used
                    size -= used
                    view = view[used:]
            self._offset = offset
            return "".join(parts)

        chunk = ""
        while length > len(chunk):
            part_offset, part = await unicode_reader(
                self.file, length, offset, self.encoding,
            )

            if not part:
                break

            chunk += part
            offset += part_offset

        if 0 < length < len(chunk):
            extra = chunk[length:]
            chunk = chunk[:length]
            offset -= len(extra.encode(self.encoding))

        self._offset = offset
        return chunk

    async def read(self, length: int = -1) -> str:
        async with self._lock:
            self._lines = None
            return await self.__read(length)

    async def write(self, data: str) -> int:
        async with self._lock:
            await self._initialize_append_offset()
            data_bytes = self.file.encode_bytes(data)
            self._text = None
            self._lines = None
            operation = self.file.write_bytes(data_bytes, self._offset)
            self._offset += len(data_bytes)

        await operation
        return len(data_bytes)

    async def readline(
        self, size: int = -1, newline: str | None = None,
    ) -> str:
        async with self._lock:
            await self._initialize_append_offset()
            if newline is None:
                newline = self.file.newline or ""
            if (
                self._text or self.errors != "strict"
                or newline != "\n" or self.file.newline is None
            ):
                self._lines = None
                return await self._read_text(size, newline)
            if size < 0 and self.encoding in _UTF8:
                raw = await self._readline_bytes()
                try:
                    line = raw.decode()
                except UnicodeDecodeError:
                    self._lines = None
                    raise
                self._offset += len(raw)
                return line
            self._lines = None
            offset = self._offset
            with io.StringIO() as fp:
                while size < 0 or fp.tell() < size:
                    length = self._READLINE_CHUNK_SIZE
                    if size >= 0:
                        length = min(length, size - fp.tell())
                    nbytes, chunk = await unicode_reader(
                        self.file, length, offset, self.encoding,
                    )
                    # A byte order mark can decode to an empty string.
                    if not nbytes:
                        break
                    offset += nbytes
                    fp.write(chunk)
                    if newline in chunk:
                        break

                fp.seek(0)
                line = fp.readline(size)
                extra = fp.read()
                if extra:
                    # Re-encoding the unread suffix may add a new BOM.
                    offset -= len(extra.encode(self.encoding)) - len(
                        "".encode(self.encoding)
                    )
                self._offset = offset
                return line


def async_open(
    file_specifier: Union[str, Path, FileIOType],
    mode: str = "r", *args: Any, **kwargs: Any,
) -> Union[BinaryFileWrapper, TextFileWrapper]:
    if isinstance(file_specifier, (str, Path)):
        afp = AIOFile(str(file_specifier), mode, *args, **kwargs)
    else:
        if args:
            raise ValueError("Arguments denied when IO[Any] opening.")
        afp = AIOFile.from_fp(file_specifier, **kwargs)

    if not afp.mode.binary:
        return TextFileWrapper(afp)

    return BinaryFileWrapper(afp)


T = TypeVar("T", bound=FileIOWrapperBase)


class FileIOCloner(Generic[T]):
    def __init__(self, file: T):
        self.source_afp = file
        self.cloned_afp: Optional[T] = None
        self._lock = asyncio.Lock()

    async def __clone(self) -> T:
        async with self._lock:
            if self.cloned_afp is not None:
                return self.cloned_afp
            cloned = self.source_afp.__class__(
                await self.source_afp.file.clone(),
            )
            try:
                await cloned._initialize_append_offset()
            except BaseException as error:
                await cloned.file._complete_cleanup(
                    cloned.close(),
                    cancellation=(
                        error if isinstance(error, asyncio.CancelledError)
                        else None
                    ),
                )
                raise
            self.cloned_afp = cloned
        return self.cloned_afp

    def __await__(self) -> Generator[Any, None, T]:
        return self.__clone().__await__()

    async def __aenter__(self) -> T:
        return await self.__clone()

    async def __aexit__(self, *_: Any) -> None:
        if self.cloned_afp is not None:
            await self.cloned_afp.close()


def clone(afp: FileIOWrapperBase) -> "FileIOCloner[FileIOWrapperBase]":
    return FileIOCloner(afp)


__all__ = (
    "BinaryFileWrapper",
    "FileIOCloner",
    "FileIOWrapperBase",
    "LineReader",
    "Reader",
    "TextFileWrapper",
    "Writer",
    "async_open",
    "clone",
    "unicode_reader",
)
